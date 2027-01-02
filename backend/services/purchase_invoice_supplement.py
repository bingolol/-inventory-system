"""无票采购后补专票的价税分离入账（GT-D07）。

背景：无票采购按成交含税全额计入存货/费用、贷记应付账款，不产生进项税；
供应商后补增值税专用发票并认证后，票认了账没动，形成票账两张皮——存货仍是
含税成本、222102 进项税额零发生额，而申报侧按认证专票抵扣，账表必然不一致。

入账口径（差额 C = 票面含税 − 采购含税，可抵扣时另有进项税 V = 票面税额）：
    借 222102 进项税额                        V
    贷/借 存货（或费用）科目：采购含税成本 → 票面成本口径
    贷/借 2202 应付账款                       C
勾稽恒等式：V = Σ存货/费用调整 + C，由凭证模板再次校验。

幂等：同一发票（PURCHASE_INVOICE_SUPPLEMENT + 发票ID）重复过账直接跳过，
存货价值调整以同一 source 二次调用直接跳过，重复认证不会重复入账；
同一采购单维度只允许一次补账，其他发票再关联/再认证显式 422 拒绝（#316/F2）。
已月结属期按发票业务日期拦截（PERIOD_CLOSED），不让补账改动已关期间。
"""
from __future__ import annotations

from account_codes import ACCOUNTS_PAYABLE
import logging
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

import models
from account_codes import ADMINISTRATIVE_EXPENSES,VAT_INPUT
from enums import AccountMoveState, CertificationStatus, InvoiceDirection, InvoiceType, OrderSourceKind, OrderStatus, TaxpayerType
from errors import BusinessError, ErrorCode
from finance_integration import post_journal
from operation_result import EntityType
from policy.taxpayer_context import context_for_date
from services.accounting_periods import is_period_closed, period_label
from utils import Q2

logger = logging.getLogger("inventory")

SOURCE_MODEL = EntityType.PURCHASE_INVOICE_SUPPLEMENT.value


def supplement_voucher_invoice(db, account_id: int, purchase_order_id: int,
                               exclude_invoice_id: int | None = None):
    """返回该采购单下已补过账的那张发票；没有则 None。

    采购单维度幂等判据（#316/F2）：补账凭证记在发票上（AccountMove.source_id=发票ID），
    「该采购单是否已补账」要经关联关系回查——linked 到本采购单的其他发票里只要有一张
    名下存在 purchase_invoice_supplement 凭证，本采购单就算已补账。
    """
    from services.general_ledger_identity import get_existing_ledger_id
    gl=get_existing_ledger_id(db,account_id)
    if gl is None:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"当前账套永久总账归属未核"})
    query = db.query(models.Invoice).join(
        models.AccountMove,
        (models.AccountMove.source_type == SOURCE_MODEL)
        & (models.AccountMove.source_id == models.Invoice.id)
        & (models.AccountMove.ledger_id == gl)
        & (models.AccountMove.is_reversal == False)
        & (models.AccountMove.state == "posted"),
    ).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == EntityType.PURCHASE_ORDER.value,
        models.Invoice.related_order_id == purchase_order_id,
    )
    if exclude_invoice_id is not None:
        query = query.filter(models.Invoice.id != exclude_invoice_id)
    return query.first()


def build_second_supplement_error(purchase_order, supplemented) -> BusinessError:
    """PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED 的统一装配（关联门与入账兜底两处共用）：
    order_no/existing 发票号给足可定位信息，报文口径只此一份。只装配不抛出，
    与真正执行拒绝的 reject_* 守卫函数区分。"""
    return BusinessError(
        code=ErrorCode.PURCHASE_ORDER_SUPPLEMENT_ALREADY_POSTED,
        data={
            "order_no": purchase_order.order_no or f"#{purchase_order.id}",
            "order_id": purchase_order.id,
            "existing_invoice_no": supplemented.invoice_no or "",
            "existing_id": supplemented.id,
        },
    )


def _required_money(value, field: str, label: str) -> Decimal:
    """金额真相源字段缺值即拒（AP-7.3）：不把 None 折成 0 继续入账。"""
    if value is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": field, "field_label": label})
    return Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if hasattr(value, "year"):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _deductible(db, account_id: int, invoice_date) -> bool:
    """按发票业务日期的身份段判断进项能否抵扣；身份无法判定时拒绝入账。

    这里不允许吞异常后按不可抵扣继续：能走到身份解析失败的情况只有「未确定 /
    基线前 / 缺生效日」，结果是已认证专票的进项被永久丢掉、账面却显示入账成功。
    缺业务日期同样属于无法判定身份，一并抛 TAXPAYER_IDENTITY_UNCONFIRMED。
    """
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND, data={"account_id": account_id})
    business_date = _as_date(invoice_date)
    if business_date is None:
        raise BusinessError(
            code=ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED,
            data={"account_id": account_id, "ref_date": "",
                  "reason": "missing_business_date",
                  "reason_label": "发票缺业务日期，无法判定所属身份段"},
        )
    # 身份未确定/基线前/缺生效日由解析器抛 TAXPAYER_IDENTITY_UNCONFIRMED，原样上抛
    context = context_for_date(db, account, business_date)
    return context.taxpayer_type == TaxpayerType.GENERAL


def prepare_supplement_adjustment(db, account_id: int, invoice):
    """给「无票采购 + 已认证专票」补记价税分离凭证与存货价值调整。

    返回调整汇票凭证；不满足条件或金额为 0 时返回 None。重复调用不会重复入账。
    """
    if invoice is None:
        return None
    if invoice.direction != InvoiceDirection.IN or invoice.invoice_type != InvoiceType.SPECIAL:
        return None
    if invoice.is_red_invoice or invoice.certification_status_l3 != CertificationStatus.CERTIFIED:
        return None
    if (invoice.related_order_type != EntityType.PURCHASE_ORDER.value
            or invoice.related_order_id is None):
        return None

    purchase_order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == invoice.related_order_id,
        models.PurchaseOrder.account_id == account_id,
    ).first()
    if purchase_order is None:
        return None
    # Invoice-driven purchases originally booked before certification may also
    # need an actual VAT separation. Source shape alone never proves that VAT
    # has already been posted.
    if purchase_order.source_type not in (OrderSourceKind.NO_INVOICE,OrderSourceKind.INVOICE):
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"PurchaseOrder.source_type","field_label":"原采购实际票据来源"})
    if purchase_order.source_type==OrderSourceKind.INVOICE:
        if purchase_order.source_invoice_id is not None:
            if purchase_order.source_invoice_id!=invoice.id:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"认证票不是实际初始采购发票"})
        elif purchase_order.auto_generated_from:
            candidates=db.query(models.Invoice.id).filter_by(account_id=account_id,invoice_no=purchase_order.auto_generated_from,
                related_order_id=purchase_order.id,related_order_type=EntityType.PURCHASE_ORDER.value,direction=InvoiceDirection.IN,is_red_invoice=False).all()
            if len(candidates)!=1 or candidates[0][0]!=invoice.id:
                raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"source_invoice_id","field_label":"实际唯一初始发票关系"})
        else:raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"source_invoice_id","field_label":"原发票驱动证据"})

    if purchase_order.status in (OrderStatus.CANCELLED, OrderStatus.SUSPENDED):
        return None

    for field, label in (("amount_without_tax_l1", "发票不含税金额"),
                         ("tax_amount_l1", "发票税额"),
                         ("amount_with_tax_l1", "发票价税合计"),
                         ("issue_date_l1", "发票开票日期")):
        if getattr(invoice, field) is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                                data={"field": f"Invoice.{field}", "field_label": label})

    from services.general_ledger_identity import get_existing_ledger_id
    gl=get_existing_ledger_id(db,account_id)
    if gl is None:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"当前账套永久总账归属未核"})
    existing_rows = db.query(models.AccountMove).filter(
        models.AccountMove.ledger_id == gl,
        models.AccountMove.source_type == SOURCE_MODEL,
        models.AccountMove.source_id == invoice.id,
        models.AccountMove.state=="posted",models.AccountMove.is_reversal==False,
    ).all()
    if existing_rows:
        if len(existing_rows)!=1 or db.query(models.AccountMove.id).filter_by(ledger_id=gl,
                reversed_entry_id=existing_rows[0].id,is_reversal=True,state=AccountMoveState.POSTED).first():
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原补票凭证已反向或多个，需核查，不能再登记"})
        from services.purchase_effective_basis import effective_purchase_basis
        basis=effective_purchase_basis(db,account_id,purchase_order)
        if basis["supplement"] is None or basis["supplement"].id!=existing_rows[0].id:
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原补票实际库存与凭证链未核"})
        return None

    invoice_date = invoice.issue_date_l1

    # 已关属期守卫（round1 审查 H1）：补票按发票业务日期入账，落入已月结属期会改动
    # 已关期间的账面，与订单链路的拦截口径一致（_invoice.py 红字冲销的 PERIOD_CLOSED）
    if is_period_closed(db, account_id, invoice_date):
        raise BusinessError(
            code=ErrorCode.PERIOD_CLOSED,
            data={
                "period": period_label(invoice_date),
                "action": "无票采购补票价税分离入账",
            },
        )

    # 采购单维度幂等（round1 审查 F2）：本发票还没有凭证，但同单其他发票已补过账时，
    # 再入账就是第二笔独立差额调整；显式拒绝。该采购单一经补账（首张票认证），
    # 不再接受任何第二张补票的关联或认证。
    supplemented = supplement_voucher_invoice(db, account_id, purchase_order.id,
                                              exclude_invoice_id=invoice.id)
    if supplemented is not None:
        raise build_second_supplement_error(purchase_order, supplemented)

    deductible = _deductible(db, account_id, invoice_date)

    from services.purchase_original_source import resolve_original_purchase_accounts
    liability,partner,partner_type,debit_codes=resolve_original_purchase_accounts(db,account_id,purchase_order.id)
    intended_vat=(_required_money(invoice.tax_amount_l1,"Invoice.tax_amount_l1","发票税额") if deductible else Decimal(0))
    old_vat=debit_codes.get(VAT_INPUT,Decimal(0))
    if old_vat and (old_vat!=intended_vat or purchase_order.source_type!=OrderSourceKind.INVOICE):
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"实际原进项税金额/来源与认证证据不一致，不能补记或重记"})
    vat_input=intended_vat-old_vat
    payable_adjustment = (
        _required_money(invoice.amount_with_tax_l1, "Invoice.amount_with_tax_l1", "发票价税合计")
        - _required_money(purchase_order.total_price_l1,
                          "PurchaseOrder.total_price_l1", "采购单价税合计"))
    inventory_total = vat_input - payable_adjustment   # 正数=冲减存货，负数=增加存货
    if vat_input == 0 and payable_adjustment == 0 and inventory_total == 0:
        return None

    if payable_adjustment and liability!=ACCOUNTS_PAYABLE:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"原采购不是供应商应付责任，补票实际含税差额须先核对垫付人/责任变化，不凭2202猜负债"})
    # ── 存货/费用分摊：按采购行含税金额占比，尾差给最后一项 ──
    po_gross = _required_money(purchase_order.total_price_l1,
                               "PurchaseOrder.total_price_l1", "采购单价税合计")
    if db.query(models.ReturnAllocation.id).filter_by(account_id=account_id,order_type="purchase_order",order_id=purchase_order.id).first():
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"原采购已有真实退货分摊，晚到认证需明确历史成本更正，不能全部塞入当前库存"})
    buckets = []  # (排序键, 商品ID或None, 原实际未分离成本)
    original_total=Decimal(0)
    for item in sorted(purchase_order.items or [], key=lambda row: row.id):
        product = db.query(models.Product).filter_by(account_id=account_id,id=item.product_id).one_or_none()
        if product is None:raise BusinessError(ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":item.product_id})
        tracked = bool(product.track_inventory_l3)
        if tracked:
            original_rows=db.query(models.StockMove).filter_by(account_id=account_id,product_id=product.id,
                                                              source_type=EntityType.PURCHASE_ORDER.value,source_id=purchase_order.id).all()
            if len(original_rows)!=1 or original_rows[0].total_cost_l2 is None or original_rows[0].quantity_l1!=item.quantity_l1:
                raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_stock_move","field_label":"实际原采购唯一库存成本流水"})
            stock=original_rows[0]
            from sqlalchemy import or_
            consumed=db.query(models.StockMove.id).filter(models.StockMove.account_id==account_id,models.StockMove.product_id==product.id,
                models.StockMove.quantity_l1<0,or_(models.StockMove.id>stock.id,models.StockMove.move_date_l1>stock.move_date_l1)).first()
            if consumed:
                raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"原采购后库存已实际出库，晚到认证需要库存与已结转成本的明确分离依据，不能把已耗用成本全塞入当前库存"})
            base=stock.total_cost_l2
        else:
            from accounting_engine import AccountingEngine
            base=AccountingEngine().purchase_original_line_cost(movement_cost=None,movement_present=False,line_net=item.total_price_l1,
                line_gross=item.amount_with_tax_l1,header_gross=purchase_order.total_price_l1,line_count=len(purchase_order.items),
                enable_vat_deduction=bool(old_vat),product_id=product.id)
        original_total+=base
        buckets.append((item.product_id,item.product_id if tracked else None,base))
    expected_cost=po_gross-old_vat
    if original_total!=expected_cost:
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"补票原实际商品成本与原凭证价税未守恒"})
    po_gross=expected_cost
    if inventory_total != 0 and (po_gross == 0 or not buckets):
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "PurchaseOrder.items",
                                  "field_label": "采购单明细（补票价税分离分摊依据）"})

    account_amounts = {}
    product_amounts = {}
    remaining = inventory_total
    for index, (_row_id, product_id, gross) in enumerate(buckets):
        if index == len(buckets) - 1:
            amount = remaining
        else:
            amount = (inventory_total * gross / po_gross).quantize(Q2, rounding=ROUND_HALF_UP)
        remaining -= amount
        if product_id is None:
            account_amounts[ADMINISTRATIVE_EXPENSES] = (
                account_amounts.get(ADMINISTRATIVE_EXPENSES, Decimal("0")) + amount)
        else:
            account_amounts[purchase_order.inventory_account_code_l3] = (
                account_amounts.get(purchase_order.inventory_account_code_l3, Decimal("0")) + amount)
            product_amounts[product_id] = product_amounts.get(product_id, Decimal("0")) + amount

    if any(code not in debit_codes for code,amount in account_amounts.items() if amount):
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"补票成本科目与原采购实际凭证不同，先核对不能猜"})
    source = {
        "partner_id": partner if liability==ACCOUNTS_PAYABLE else purchase_order.supplier_id,
        "vat_input": vat_input,
        "inventory_adjustments": [
            {"account_code": code, "amount": amount}
            for code, amount in account_amounts.items() if amount != 0
        ],
        "payable_adjustment": payable_adjustment,
        "source_model": SOURCE_MODEL,
        "source_id": invoice.id,
        # 采购单引用随凭证落列（#331）：应用层「一单一补账」判据之外的 DB 层兜底，
        # (source_type, purchase_order_ref) 部分唯一索引在并发/直写时拦第二张
        "purchase_order_ref": purchase_order.id,
        "date": invoice_date,
    }
    return purchase_order,product_amounts,source,inventory_total


def post_supplement_adjustment(db,account_id:int,invoice,*,operator):
    """One actual writer, used only by the canonical child command."""
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.plan.command_name!="PostInvoiceSupplement":
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"补票过账必须通过正式原票子命令"})
    prepared=prepare_supplement_adjustment(db,account_id,invoice)
    if prepared is None:return None
    purchase_order,product_amounts,source,inventory_total=prepared
    from engine_inventory import InventoryEngine
    inventory_engine=InventoryEngine(db)
    for product_id,amount in product_amounts.items():
        if amount!=0:
            inventory_engine.adjust_value(account_id=account_id,product_id=product_id,delta_value=-amount,
                source_type=SOURCE_MODEL,source_id=invoice.id,operator=operator,move_date=source["date"])
    move=post_journal(db,account_id,EntityType.PURCHASE_INVOICE_SUPPLEMENT,source)
    return {"move_id":move.id,"invoice_id":invoice.id,"purchase_order_id":purchase_order.id,
            "inventory_total":str(inventory_total),"vat_input":str(source["vat_input"]),
            "payable_adjustment":str(source["payable_adjustment"])}
