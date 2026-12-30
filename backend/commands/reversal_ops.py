"""冲销操作 — 取消/删除订单时反转收款/付款/银行流水

本模块提供模块级函数：
- reverse_receipts / reverse_payments — 批量冲销（被 order_lifecycle 调用）
- reverse_single_receipt / reverse_single_payment — 单笔冲销（被 cash_commands Handler 调用）
- reverse_bank_transaction — 单笔银行流水冲销（被 personal_advance_commands 调用）

设计原则：
- 生成反向分录（非删除），保留审计痕迹
- 银行余额同步回滚
- 重置关联订单的付款状态

凭证冲红口径（#476）：单笔与批量冲销都逐笔冲红原收款/付款凭证，不设测试开关——
红字发票级联、整单取消（含显式已实际退款）都走同一条路径；已冲销的收付款由
reverse_single_* 的幂等键识别并返回原冲销行，不重复生成反向凭证。
测试构造历史遗留形态（收付款已冲、凭证未冲）用 test_support 里的上下文旁路，
不改生产函数签名。

整单取消与收付款（BR-6）：默认拒绝带有效收付款的取消（services.order_cancel_guard），
须先单笔冲销收付款再取消；用户显式确认已实际退款时，取消流程复用这里的
reverse_receipts / reverse_payments 逐笔冲销，与逐笔冲销后取消结果一致。
"""

from datetime import datetime
from typing import Optional

import models
from engine_bank import BankEngine
from enums import PaymentMethod, TransactionType
from errors import BusinessError, ErrorCode
from finance_integration import require_reversal_move, reverse_journal
from lineage import reads, writes
from operation_result import EntityType
from services.expense_payment_allocations import (
    allocated_expense_ids, mirror_reversal_allocations,
)
from services.payable_status import recalculate_payment_status
from services.manual_cash_policy import require_manual_cash_writes_enabled
from services.receivable_status import recalculate_sale_order_status
from services.personal_advance_link import get_linked_advance
from utils import _d


def _inherited_flow_category(db, account_id: int, original_tx_id):
    """冲红镜像流水继承原流水的现金流量分类（#216）

    冲红镜像原流水的业务性质：现金流类别描述业务事实，不因资金方向反转而变，
    继承原记录才能让冲红行与原行在同一分类下正负对冲、三分项净额归零。
    原记录缺分类时显式报错，不得用猜值顶替（AP-7.3/G-40）。
    """
    if original_tx_id is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "BankTransaction.flow_category_l2",
                  "details": "冲红找不到原银行流水，无法继承现金流量分类"},
        )
    tx = db.query(models.BankTransaction).filter(
        models.BankTransaction.id == original_tx_id,
        models.BankTransaction.account_id == account_id,
    ).first()
    if tx is None or not tx.flow_category_l2:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "BankTransaction.flow_category_l2", "transaction_id": original_tx_id,
                  "details": f"原银行流水 #{original_tx_id} 缺现金流量分类，无法冲红；请先修复原流水数据"},
        )
    return tx.flow_category_l2


@reads(models.Receipt.amount_l1)
@reads(models.Receipt.receipt_date_l1)
@writes(models.Receipt.amount_l1)
@writes(models.Receipt.receipt_date_l1)
def reverse_single_receipt(db, account_id: int, receipt_id: int, date: Optional[datetime] = None):
    """红冲单笔收款：生成反向收款 + 反向银行流水 + 回滚余额 + 冲红凭证。

    幂等性：通过 description 匹配 "冲销收款 #{原id}" 判断是否已被红冲过。
    业务路径一律冲红凭证，无跳过开关。

    date: 冲销业务日期，默认取原始收款的 receipt_date_l1（BR-21：禁止用 datetime.now() 回退）。
    """

    receipt = db.query(models.Receipt).filter(
        models.Receipt.id == receipt_id,
        models.Receipt.account_id == account_id,
    ).first()
    if not receipt:
        return None

    original_amount = _d(receipt.amount_l1)
    if original_amount <= 0:
        return None

    existing_reversal = db.query(models.Receipt).filter(
        models.Receipt.account_id == account_id,
        models.Receipt.amount_l1 < 0,
        models.Receipt.description == f"冲销收款 #{receipt.id}",
    ).first()
    if existing_reversal:
        return existing_reversal
    if not receipt.bank_account_id or not receipt.bank_transaction_id:
        require_manual_cash_writes_enabled()

    reversal = models.Receipt(
        account_id=account_id,
        receipt_type=receipt.receipt_type,
        source_type=receipt.source_type,
        source_id=receipt.source_id,
        settled_entity_type=receipt.settled_entity_type,
        settled_entity_id=receipt.settled_entity_id,
        amount_l1=-original_amount,
        receipt_method=receipt.receipt_method,
        receipt_date_l1=date or receipt.receipt_date_l1,
        bank_account_id=receipt.bank_account_id,
        description=f"冲销收款 #{receipt.id}",
    )
    db.add(reversal)
    db.flush()

    if receipt.bank_account_id:
        reversal_tx = BankEngine(db, account_id).record_transaction(
            bank_account_id=receipt.bank_account_id,
            transaction_type=TransactionType.OUTFLOW,
            amount=original_amount,
            transaction_date=date or receipt.receipt_date_l1,
            description=f"冲销收款: {reversal.description}",
            flow_category=_inherited_flow_category(db, account_id, receipt.bank_transaction_id),
            source_type=EntityType.RECEIPT,
            source_id=reversal.id,
            allow_overdraft=True,
        )
        reversal.bank_transaction_id = reversal_tx.id

    # 无论是否走银行（现金收款也过账），红冲都必须反向原凭证
    require_reversal_move(
        reverse_journal(db, account_id, EntityType.RECEIPT, receipt.id), "收款单", receipt.id)

    if receipt.settled_entity_type == EntityType.SALE_ORDER:
        # #179：撤销一笔收款后按剩余累计净收款回退状态（分期收满后撤一笔应回到部分收款），
        # 不再无条件写未收款。
        recalculate_sale_order_status(db, account_id, receipt.settled_entity_id)
    elif receipt.settled_entity_type == EntityType.INVOICE and receipt.settled_entity_id:
        # R3 方案 a：挂发票收款经发票链计入订单已收，红冲同一笔时按链路回退该单状态。
        linked_invoice = db.query(models.Invoice).filter(
            models.Invoice.id == receipt.settled_entity_id,
            models.Invoice.account_id == account_id,
        ).first()
        if (linked_invoice is not None
                and linked_invoice.related_order_type == EntityType.SALE_ORDER.value
                and linked_invoice.related_order_id):
            recalculate_sale_order_status(db, account_id, linked_invoice.related_order_id)

    db.flush()
    return reversal


@reads(models.Payment.amount_l1)
@reads(models.Payment.payment_date_l1)
@reads(models.Payment.withholding_tax_amount_l1)
@writes(models.Payment.amount_l1)
@writes(models.Payment.payment_date_l1)
@writes(models.Payment.withholding_tax_amount_l1)
def reverse_single_payment(db, account_id: int, payment_id: int, date: Optional[datetime] = None):
    """红冲单笔付款：生成反向付款 + 反向银行流水 + 回滚余额 + 冲红凭证。

    幂等性：通过 description 匹配 "冲销付款 #{原id}" 判断是否已被红冲过。
    业务路径一律冲红凭证，无跳过开关。

    date: 冲销业务日期，默认取原始付款的 payment_date_l1（BR-21：禁止用 datetime.now() 回退）。
    """

    payment = db.query(models.Payment).filter(
        models.Payment.id == payment_id,
        models.Payment.account_id == account_id,
    ).first()
    if not payment:
        return None

    original_amount = _d(payment.amount_l1)
    if original_amount <= 0:
        return None

    existing_reversal = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.amount_l1 < 0,
        models.Payment.description == f"冲销付款 #{payment.id}",
    ).first()
    if existing_reversal:
        return existing_reversal

    linked_advance = get_linked_advance(db, account_id, payment.id)
    if linked_advance:
        # 归属真相源是分配明细（#305）：该垫付单有活跃分配行即视为有未冲红偿还
        active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
            models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
            models.PersonalAdvanceRepaymentAllocation.advance_id == linked_advance.id,
            models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
        ).count()
        if active_repayments > 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"付款单 #{payment.id} 关联的垫付明细 {linked_advance.advance_no} 有 {active_repayments} 笔未冲红偿还，请先冲红偿还记录再冲红付款",
                      "payment_id": payment.id, "advance_id": linked_advance.id},
                ai_instruction=f"STOP_RETRYING. 先冲红垫付单 #{linked_advance.id} 的全部偿还记录，再冲红付款单 #{payment.id}。",
            )

    # 旧版个人垫付付款可能已生成银行流水却未回填 Payment.bank_account_id，
    # 冲红时从原流水反查账户，确保错误扣款也能退回。
    bank_account_id = payment.bank_account_id
    if bank_account_id is None and payment.bank_transaction_id is not None:
        original_tx = db.query(models.BankTransaction).filter(
            models.BankTransaction.id == payment.bank_transaction_id,
            models.BankTransaction.account_id == account_id,
        ).first()
        if original_tx:
            bank_account_id = original_tx.bank_account_id

    if payment.payment_method != PaymentMethod.PRIVATE_ADVANCE and (
            not bank_account_id or not payment.bank_transaction_id):
        require_manual_cash_writes_enabled()

    # B 类（§2.9）：代扣税额的 NULL 是「不知道」，缺值当 0 会静默改写冲销金额
    if payment.withholding_tax_amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "withholding_tax_amount_l1", "field_label": "付款代扣税额"},
        )
    reversal = models.Payment(
        account_id=account_id,
        payment_type=payment.payment_type,
        source_type=payment.source_type,
        source_id=payment.source_id,
        settled_entity_type=payment.settled_entity_type,
        settled_entity_id=payment.settled_entity_id,
        amount_l1=-original_amount,
        withholding_tax_amount_l1=-_d(payment.withholding_tax_amount_l1),
        payment_method=payment.payment_method,
        payment_date_l1=date or payment.payment_date_l1,
        tax_type=payment.tax_type,
        tax_period=payment.tax_period,
        tax_declaration_id=payment.tax_declaration_id,
        bank_account_id=bank_account_id,
        description=f"冲销付款 #{payment.id}",
    )
    db.add(reversal)
    db.flush()

    if bank_account_id:
        reversal_tx = BankEngine(db, account_id).record_transaction(
            bank_account_id=bank_account_id,
            transaction_type=TransactionType.INFLOW,
            amount=original_amount,
            transaction_date=date or payment.payment_date_l1,
            description=f"冲销付款: {reversal.description}",
            flow_category=_inherited_flow_category(db, account_id, payment.bank_transaction_id),
            source_type=EntityType.PAYMENT,
            source_id=reversal.id,
            allow_overdraft=True,
        )
        reversal.bank_transaction_id = reversal_tx.id

    # 无银行账户的公司现金付款、个人垫付付款同样有付款凭证，必须冲红总账；
    # 只在有银行流水时才冲账会把 2241/1001 的凭证留在账上。
    require_reversal_move(
        reverse_journal(db, account_id, EntityType.PAYMENT, payment.id), "付款单", payment.id)

    if linked_advance and not linked_advance.is_reversed:
        linked_advance.is_reversed = True
        linked_advance.reversed_at = datetime.now()

    expense_ids = []
    if payment.payment_type == EntityType.EXPENSE.value:
        expense_ids = allocated_expense_ids(db, account_id, payment.id)
        if expense_ids:
            # 冲红发票凭证已按原分摊重建 2202 贷方行；镜像负数分摊行后
            # 每张费用的累计已付、状态和 payment_id 才能逐张回落。
            mirror_reversal_allocations(db, account_id, payment.id, reversal.id)
        if payment.settled_entity_type == EntityType.EXPENSE:
            expense_ids.append(payment.settled_entity_id)
    for expense_id in dict.fromkeys(expense_ids):
        recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, expense_id)

    if payment.settled_entity_type == EntityType.PURCHASE_ORDER and payment.payment_type == "purchase":
        recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, payment.settled_entity_id)

    db.flush()
    return reversal


def reverse_receipts(db, account_id: int, sale_order_id: int, *, operator: str) -> None:
    """冲销销售单关联的所有有效收款（直接挂订单的 + 经销项发票挂进来的），
    委托 reverse_single_receipt 逐笔冲红凭证；已冲销的不重冲。"""

    from services.order_cancel_guard import (
        active_receipts_for_sale,
        ensure_cash_reversal_periods_open,
    )

    receipts = active_receipts_for_sale(db, account_id, sale_order_id)
    ensure_cash_reversal_periods_open(db, account_id, receipts, "收款", "receipt_date_l1")
    from commands.base import dispatch
    from commands.cash_commands import ReverseReceipt
    for receipt in receipts:
        dispatch(ReverseReceipt(account_id=account_id,operator=operator,receipt_id=receipt.id),db)

    sale_order = db.query(models.SaleOrder).filter(
        models.SaleOrder.id == sale_order_id,
        models.SaleOrder.account_id == account_id,
    ).first()
    if sale_order:
        # #179：与单笔红冲同一套派生规则，全部收款冲掉后累计净收款归零，状态自然回 unpaid
        recalculate_sale_order_status(db, account_id, sale_order_id)

    db.flush()


def reverse_payments(db, account_id: int, purchase_order_id: int, *, operator: str) -> None:
    """冲销采购单关联的所有有效付款，委托 reverse_single_payment 逐笔冲红凭证；
    已冲销的不重冲。"""

    from services.order_cancel_guard import (
        active_payments_for_purchase,
        ensure_cash_reversal_periods_open,
    )

    payments = active_payments_for_purchase(db, account_id, purchase_order_id)
    ensure_cash_reversal_periods_open(db, account_id, payments, "付款", "payment_date_l1")
    from commands.base import dispatch
    from commands.cash_commands import ReversePayment
    for payment in payments:
        dispatch(ReversePayment(account_id=account_id,operator=operator,payment_id=payment.id),db)

    purchase_order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == purchase_order_id,
        models.PurchaseOrder.account_id == account_id,
    ).first()
    if purchase_order:
        # 与单笔冲红同一套派生规则：按有效退货净额与累计净付款重算状态
        recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, purchase_order.id)

    db.flush()


def reverse_bank_transaction(db, account_id: int, tx_id: int, date: Optional[datetime] = None) -> Optional[models.BankTransaction]:
    """红冲单笔银行交易：reverse_journal 红冲原始凭证 → 反向流水

    date: 冲销业务日期，默认取原始流水的 transaction_date（BR-21：禁止用 datetime.now() 回退）。
    """

    tx = db.query(models.BankTransaction).filter(
        models.BankTransaction.id == tx_id,
        models.BankTransaction.account_id == account_id,
    ).first()
    if not tx:
        return None

    original_amount = _d(tx.amount_l1)
    if original_amount <= 0:
        return None

    existing = db.query(models.BankTransaction).filter(
        models.BankTransaction.source_type == EntityType.REVERSAL,
        models.BankTransaction.source_id == tx_id,
        models.BankTransaction.account_id == account_id,
    ).first()
    if existing:
        return existing

    bank = db.query(models.BankAccount).filter(
        models.BankAccount.id == tx.bank_account_id,
        models.BankAccount.account_id == account_id,
    ).first()
    if not bank:
        return None

    # A raw bank fact has no journal to reverse. Do not initialize ledger or
    # Chart of Accounts as a hidden side effect of mirroring documentary funds.
    from services.bank_source import original_bank_move
    if original_bank_move(db, tx) is not None:
        require_reversal_move(reverse_journal(db, account_id, EntityType.BANK_ENTRY, tx_id),
                              "银行流水", tx_id)

    # 原流水标记冲红：部分唯一索引只看 is_reversed=0，冲红后同流水号可重录
    tx.is_reversed = True
    tx.reversed_at = datetime.now()

    # 冲红流水镜像原流水的业务性质：现金流类别描述业务事实，不因资金方向反转而变，
    # 继承原记录才能让冲红行与原行在同一分类下正负对冲、三分项净额归零（#216）。
    reversal = BankEngine(db, account_id).record_transaction(
        bank_account_id=tx.bank_account_id,
        transaction_type=TransactionType.OUTFLOW if tx.transaction_type == TransactionType.INFLOW else TransactionType.INFLOW,
        amount=original_amount,
        transaction_date=date or tx.transaction_date_l1,
        description=f"冲销银行交易 #{tx.id}",
        flow_category=_inherited_flow_category(db, account_id, tx.id),
        source_type=EntityType.REVERSAL,
        source_id=tx_id,
        allow_overdraft=True,
    )
    return reversal
