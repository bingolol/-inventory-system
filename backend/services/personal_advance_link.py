"""付款单与个人垫付明细的唯一关联入口。

- 新付款（payment_method=private_advance）在付款凭证之外生成一条垫付明细，
  明细不单独过账，避免 2241 重复挂账。
- 旧付款可通过补建入口挂接明细，但必须先核对原付款凭证确实贷记 2241。
- 个人垫付采购（发票 quick 接口 payment_method=private_advance）同样生成明细，
  挂接到采购单；冲红/取消采购单时同步关账。
- 直接路由个人垫付建卡的固定资产同样生成明细，挂接到资产；
  资产删除时同步关账。
"""
from __future__ import annotations

from enums import AccountMoveState, PersonalAdvanceStatus

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

import models
from enums import PERSONAL_ADVANCE_DEBIT_ACCOUNTS, OrderStatus, PaymentMethod
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.payable_status import recalculate_payment_status
from services.reversal_status import reversed_ids
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from utils.sequencer import next_advance_no
from account_codes import BANK_DEPOSITS, CASH_ON_HAND, OTHER_PAYABLES

LINKED_ENTITY_TYPE = EntityType.PAYMENT.value
LINKED_EXPENSE_TYPE = "expense_direct"
LINKED_PURCHASE_TYPE = EntityType.PURCHASE_ORDER.value
LINKED_ASSET_TYPE = EntityType.FIXED_ASSET.value


def get_linked_expense_advance(db, account_id: int, expense_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_EXPENSE_TYPE,
        models.PersonalAdvance.settled_entity_id == expense_id,
    ).first()


@writes(models.PersonalAdvance.amount_l2)
@writes(models.PersonalAdvance.advance_date_l1)
@writes(models.PersonalAdvance.paid_amount_l4)
def record_linked_advance(db, account_id: int, *, advancer_name: str, amount,
                          advance_date, debit_account_code: str,
                          settled_entity_type: str, settled_entity_id: int,
                          description: str):
    """关联单据派生垫付明细的唯一落库点（amount_l2）。

    金额由调用方从来源单据算定：费用/付款/采购取该单据价税合计，
    固定资产取已过账凭证里 2241 贷方合计。明细不单独过账，只做按人追溯与偿还台账。
    """
    advance = models.PersonalAdvance(
        account_id=account_id,
        advance_no=next_advance_no(db, account_id),
        advancer_name=advancer_name[:100],
        amount_l2=_d(amount).quantize(Q2, rounding=ROUND_HALF_UP),
        advance_date_l1=advance_date,
        debit_account_code=debit_account_code,
        settled_entity_type=settled_entity_type,
        settled_entity_id=settled_entity_id,
        description=description[:500],
        image_url="",
        repayment_status=PersonalAdvanceStatus.UNPAID,
        paid_amount_l4=Decimal("0"),
        is_reversed=False,
    )
    db.add(advance)
    db.flush()
    return advance


@reads(models.Expense.amount_l1)
@reads(models.Expense.expense_date_l1)
def create_linked_expense_advance(db, account_id: int, expense, advancer_name: str, debit_account_code: str):
    if get_linked_expense_advance(db, account_id, expense.id):
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"费用 #{expense.id} 已关联个人垫付明细"})
    advance = record_linked_advance(
        db, account_id, advancer_name=advancer_name.strip(),
        amount=expense.amount_l1, advance_date=expense.expense_date_l1,
        debit_account_code=debit_account_code,
        settled_entity_type=LINKED_EXPENSE_TYPE, settled_entity_id=expense.id,
        description=f"由个人垫付费用 #{expense.id} 生成",
    )
    recalculate_payment_status(db, account_id, EntityType.EXPENSE.value, expense.id)
    return advance


def _linked_payment_advance_query(db, account_id: int, payment_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_ENTITY_TYPE,
        models.PersonalAdvance.settled_entity_id == payment_id,
    )


def get_linked_advance(db, account_id: int, payment_id: int):
    return _linked_payment_advance_query(db, account_id, payment_id).first()


def get_unique_linked_advance(db, account_id: int, payment_id: int):
    """Source evidence may not choose an arbitrary historical advance."""
    rows = _linked_payment_advance_query(db, account_id, payment_id).limit(2).all()
    if len(rows) > 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "原付款个人垫付明细不唯一，待核"})
    return rows[0] if rows else None


def linked_advances_by_payment_ids(db, account_id: int, payment_ids: list[int]) -> dict:
    if not payment_ids:
        return {}
    rows = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_ENTITY_TYPE,
        models.PersonalAdvance.settled_entity_id.in_(payment_ids),
    ).all()
    return {row.settled_entity_id: row for row in rows}


@reads(models.Payment.amount_l1)
@reads(models.Payment.payment_date_l1)
def create_linked_advance(db, account_id: int, payment, *, advancer_name: str,
                          debit_account_code: str, description: str = ""):
    existing = get_linked_advance(db, account_id, payment.id)
    if existing:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 已有垫付明细 #{existing.id}（{existing.advance_no}），不能重复建单",
                  "payment_id": payment.id, "advance_id": existing.id},
            ai_instruction="STOP_RETRYING. 该付款已关联垫付明细，请直接偿还或冲红原记录。",
        )
    name = (advancer_name or "").strip()
    if not name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付付款必须明确填写实际垫付人姓名"},
            ai_instruction="STOP_RETRYING. 请由用户提供实际垫付人，不得使用默认姓名。",
        )
    return record_linked_advance(
        db, account_id, advancer_name=name,
        amount=payment.amount_l1, advance_date=payment.payment_date_l1,
        debit_account_code=debit_account_code,
        settled_entity_type=LINKED_ENTITY_TYPE, settled_entity_id=payment.id,
        description=description or f"由付款单 #{payment.id} 生成",
    )


def posted_original_move(db, account_id: int, source_type: str, source_id: int):
    """Read only a unique active original in an already existing authorized ledger."""
    from services.general_ledger_identity import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
    originals = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id, AccountMove.source_type == source_type,
        AccountMove.source_id == source_id, AccountMove.is_reversal.is_(False),
        AccountMove.state == "posted",
    ).all()
    active = [move for move in originals if db.query(AccountMove.id).filter_by(
        ledger_id=ledger_id, reversed_entry_id=move.id, is_reversal=True, state=AccountMoveState.POSTED).first() is None]
    if len(active) > 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"details":"原业务存在多个有效原凭证，不得猜测最近一张来补建垫付"})
    return active[0] if active else None


def _posted_journal_rows(db, account_id: int, source_type: str, source_id: int):
    """读取唯一有效原凭证行，不隐式创建任何账簿。"""
    move = posted_original_move(db, account_id, source_type, source_id)
    if move is None:
        return None
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == move.ledger_id).all()
    return [(account.code, _d(line.debit_l2), _d(line.credit_l2)) for line, account in rows]


def _payment_journal_rows(db, account_id: int, payment_id: int):
    return _posted_journal_rows(db, account_id, EntityType.PAYMENT.value, payment_id)


def _advance_debit_code(rows) -> Optional[str]:
    debit_codes = [code for code, debit, _ in rows if debit > 0]
    for code in debit_codes:
        if code in PERSONAL_ADVANCE_DEBIT_ACCOUNTS:
            return code
    return debit_codes[0] if debit_codes else None


def prepare_existing_payment(db, account_id: int, payment, *, advancer_name: str,
                          amount: Decimal, advance_date: date,
                          description: str = ""):
    if payment.payment_method != "private_advance":
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 不是个人垫付付款，不能补建垫付明细"},
        )
    if payment.bank_account_id is not None or payment.bank_transaction_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 仍带公司银行账户/流水，不属于个人垫付，不能补建垫付明细"},
            ai_instruction="STOP_RETRYING. 请先核对并更正该付款的银行流水。",
        )
    if _d(payment.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP) != _d(amount).quantize(Q2, rounding=ROUND_HALF_UP):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"补建金额 {amount} 与付款金额 {payment.amount_l1} 不一致"},
        )
    if payment.payment_date_l1.date() != advance_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"补建日期 {advance_date} 与付款日期 {payment.payment_date_l1.date()} 不一致"},
        )
    if _d(payment.amount_l1) <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 不是有效正向付款，不能补建垫付明细"},
        )
    if payment.id in reversed_ids(db, models.Payment, account_id, [payment.id]):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 已冲红，不能补建垫付明细"},
        )
    rows = _payment_journal_rows(db, account_id, payment.id)
    if not rows:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未找到付款单 #{payment.id} 的已过账凭证，不能补建垫付明细"},
        )
    credit_2241 = sum((credit for code, _, credit in rows if code.startswith(OTHER_PAYABLES)), Decimal("0"))
    credit_cash = sum((credit for code, _, credit in rows if code.startswith((CASH_ON_HAND, BANK_DEPOSITS))), Decimal("0"))
    if credit_2241.quantize(Q2, rounding=ROUND_HALF_UP) != _d(payment.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP) or credit_cash != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 的凭证未按个人垫付贷记 2241（2241 贷方 {credit_2241}，现金/银行贷方 {credit_cash}），不能补建；请先冲红并按正确方式重记",
                  "payment_id": payment.id},
            ai_instruction="STOP_RETRYING. 旧错误扣款必须先冲红，不能用垫付明细掩盖银行错账。",
        )
    debit_code = _advance_debit_code(rows)
    if not debit_code:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款单 #{payment.id} 的凭证没有可识别的借方科目，不能补建垫付明细"},
        )
    move = posted_original_move(db, account_id, EntityType.PAYMENT.value, payment.id)
    if move is None or move.date_l1 != advance_date:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details":"付款原始日期与唯一实际凭证不一致"})
    if get_linked_advance(db, account_id, payment.id) is not None:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"该付款已关联垫付明细，不能重复补建"})
    if not (advancer_name or "").strip():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"必须填写实际垫付人姓名"})
    return debit_code, move


def link_existing_payment(db, account_id: int, payment, *, advancer_name: str,
                          amount: Decimal, advance_date: date,
                          description: str = ""):
    debit_code, _ = prepare_existing_payment(db, account_id, payment, advancer_name=advancer_name,
        amount=amount, advance_date=advance_date, description=description)
    return create_linked_advance(
        db, account_id, payment,
        advancer_name=advancer_name, debit_account_code=debit_code,
        description=description or f"由付款单 #{payment.id} 补建垫付明细",
    )


# ═══════════════════════════════════════════════════════════
# 个人垫付采购 — 明细与采购单的关联
# ═══════════════════════════════════════════════════════════

def _advance_date_to_datetime(value) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    return datetime.fromisoformat(str(value))


def get_linked_purchase_advance(db, account_id: int, purchase_order_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_PURCHASE_TYPE,
        models.PersonalAdvance.settled_entity_id == purchase_order_id,
    ).first()


@reads(models.PurchaseOrder.total_price_l1)
@reads(models.PurchaseOrder.purchase_date_l1)
def prepare_linked_purchase_advance(db, account_id: int, order, *, advancer_name: str,
                                   advance_date, description: str = ""):
    if getattr(order, "payment_method", None) != PaymentMethod.PRIVATE_ADVANCE:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 不是个人垫付采购，不能生成垫付明细"},
        )
    existing = get_linked_purchase_advance(db, account_id, order.id)
    if existing:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"采购单 #{order.id} 已有垫付明细 #{existing.id}（{existing.advance_no}），不能重复建单",
                  "purchase_order_id": order.id, "advance_id": existing.id},
            ai_instruction="STOP_RETRYING. 该采购已关联垫付明细，请直接偿还或冲红原记录。",
        )
    name = (advancer_name or "").strip()
    if not name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付采购必须明确填写实际垫付人姓名"},
            ai_instruction="STOP_RETRYING. 请由用户提供实际垫付人，不得使用默认姓名。",
        )
    if order.total_price_l1 is None or _d(order.total_price_l1) <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 价税合计无效，不能生成垫付明细"},
        )
    order_date = order.purchase_date_l1.date() if isinstance(order.purchase_date_l1, datetime) else order.purchase_date_l1
    advance_dt = _advance_date_to_datetime(advance_date)
    if advance_dt.date() < order_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"垫付日期 {advance_dt.date()} 早于采购日期 {order_date}，属于预付场景；请分别核对并记录预付款"},
        )
    rows = _posted_journal_rows(db, account_id, LINKED_PURCHASE_TYPE, order.id)
    if not rows:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未找到采购单 #{order.id} 的已过账凭证，不能生成垫付明细"},
        )
    credit_2241 = sum((credit for code, _, credit in rows if code.startswith(OTHER_PAYABLES)), Decimal("0"))
    credit_cash = sum((credit for code, _, credit in rows if code.startswith((CASH_ON_HAND, BANK_DEPOSITS))), Decimal("0"))
    if credit_2241.quantize(Q2, rounding=ROUND_HALF_UP) != _d(order.total_price_l1).quantize(Q2, rounding=ROUND_HALF_UP) or credit_cash != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 的凭证未按个人垫付贷记 2241（2241 贷方 {credit_2241}，现金/银行贷方 {credit_cash}），不能生成垫付明细",
                  "purchase_order_id": order.id},
        )
    debit_code = _advance_debit_code(rows) or order.inventory_account_code_l3
    if debit_code is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "PurchaseOrder.inventory_account_code_l3",
                  "field_label": "采购订单库存科目", "purchase_order_id": order.id},
        )
    move = posted_original_move(db, account_id, LINKED_PURCHASE_TYPE, order.id)
    if move is None or move.date_l1 != order_date:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"采购原业务日与唯一正式凭证不一致"})
    return name, advance_dt, debit_code, move


@reads(models.PurchaseOrder.total_price_l1)
@reads(models.PurchaseOrder.purchase_date_l1)
def create_linked_purchase_advance(db, account_id: int, order, *, advancer_name: str,
                                   advance_date, description: str = ""):
    """为个人垫付采购单生成垫付明细。

    明细不单独过账：2241 负债由采购凭证（贷 2241 价税合计）承载，
    明细只负责按人追溯与偿还台账。生成前核对凭证确已贷记 2241。
    """
    name, advance_dt, debit_code, _ = prepare_linked_purchase_advance(
        db, account_id, order, advancer_name=advancer_name, advance_date=advance_date, description=description)
    advance = record_linked_advance(
        db, account_id, advancer_name=name,
        amount=order.total_price_l1, advance_date=advance_dt,
        debit_account_code=debit_code,
        settled_entity_type=LINKED_PURCHASE_TYPE, settled_entity_id=order.id,
        description=description or f"由采购单 #{order.id} 生成",
    )
    recalculate_payment_status(db, account_id, EntityType.PURCHASE_ORDER.value, order.id)
    return advance


def link_existing_purchase(db, account_id: int, order, *, advancer_name: str,
                           amount, advance_date, description: str = ""):
    """为旧数据中已贷记 2241 却没有垫付明细的采购单补建明细（不重复过账）。"""
    if getattr(order, "payment_method", None) != PaymentMethod.PRIVATE_ADVANCE:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 不是个人垫付采购，不能补建垫付明细"},
        )
    if order.status == OrderStatus.CANCELLED:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 已取消，不能补建垫付明细"},
        )
    if _d(order.total_price_l1).quantize(Q2, rounding=ROUND_HALF_UP) != _d(amount).quantize(Q2, rounding=ROUND_HALF_UP):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"补建金额 {amount} 与采购单价税合计 {order.total_price_l1} 不一致"},
        )
    return create_linked_purchase_advance(
        db, account_id, order,
        advancer_name=advancer_name, advance_date=advance_date,
        description=description or f"由采购单 #{order.id} 补建垫付明细",
    )


def _purchase_advance_unverified(order, details: str) -> BusinessError:
    return BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
        "field": "purchase_order_advance", "field_label": "实际原采购及唯一有效个人垫付责任",
        "purchase_order_id": order.id, "details": details,
    }, ai_instruction="STOP_RETRYING. 先核对实际原采购、原凭证与垫付人及偿还原次，本次不猜测或补记。")


def _purchase_advance_for_reversal(db, account_id: int, order) -> Optional[models.PersonalAdvance]:
    """Existing posted purchases require exact current liability evidence, not the first linked row."""
    if order.account_id != account_id:
        raise _purchase_advance_unverified(order, "原采购不属于当前账本")
    rows = db.query(models.PersonalAdvance).filter_by(
        account_id=account_id, settled_entity_type=LINKED_PURCHASE_TYPE, settled_entity_id=order.id,
    ).all()
    if order.payment_method not in (PaymentMethod.PRIVATE_ADVANCE, PaymentMethod.COMPANY):
        raise _purchase_advance_unverified(order, "原采购实际付款方式待核")
    private = order.payment_method == PaymentMethod.PRIVATE_ADVANCE
    if len(rows) > 1 or (private and len(rows) != 1):
        raise _purchase_advance_unverified(order, "原采购的个人垫付明细缺失或不唯一")
    if not rows:
        return None
    advance = rows[0]
    if advance.is_reversed is not False:
        if private or advance.is_reversed is not True:
            raise _purchase_advance_unverified(order, "原采购的个人垫付已冲红或实际状态待核")
        return None
    if not (advance.advancer_name or "").strip() or advance.advance_date_l1 is None:
        raise _purchase_advance_unverified(order, "实际垫付人或发生日期缺失")
    if private and (advance.amount_l1 is not None or advance.amount_l2 is None
                    or advance.amount_l2 != order.total_price_l1
                    or advance.amount_l2 <= 0 or order.purchase_date_l1 is None
                    or _advance_date_to_datetime(advance.advance_date_l1).date()
                    < _advance_date_to_datetime(order.purchase_date_l1).date()):
        raise _purchase_advance_unverified(order, "派生垫付金额、形态或实际发生日期与原采购冲突")
    return advance


@reads(models.PurchaseOrder.total_price_l1)
@reads(models.PurchaseOrder.purchase_date_l1)
@reads(models.PersonalAdvance.amount_l2)
def require_purchase_advance_source(db, account_id: int, order) -> Optional[models.PersonalAdvance]:
    """Pre-mutation check of the original effective purchase and its named obligation.

    A company purchase may have no advance; its separately posted advance, if
    present, is still closed only by the existing exact child contract.
    """
    advance = _purchase_advance_for_reversal(db, account_id, order)
    if order.payment_method != PaymentMethod.PRIVATE_ADVANCE:
        return advance
    from services.purchase_original_source import resolve_original_purchase_accounts

    liability, _, _, _ = resolve_original_purchase_accounts(db, account_id, order.id)
    move = posted_original_move(db, account_id, LINKED_PURCHASE_TYPE, order.id)
    rows = _posted_journal_rows(db, account_id, LINKED_PURCHASE_TYPE, order.id)
    if move is None or not rows or len(rows) != len(move.line_ids):
        raise _purchase_advance_unverified(order, "唯一实际有效原采购凭证或分录缺失")
    credit = sum((cr-dr for code, dr, cr in rows if code.startswith(OTHER_PAYABLES)), Decimal("0"))
    company_funds = any((dr or cr) for code, dr, cr in rows if code.startswith((CASH_ON_HAND, BANK_DEPOSITS)))
    own_voucher = db.query(AccountMove.id).filter_by(
        ledger_id=move.ledger_id, source_type=EntityType.PERSONAL_ADVANCE.value, source_id=advance.id,
    ).first()
    if (liability != OTHER_PAYABLES or move.date_l1 != _advance_date_to_datetime(order.purchase_date_l1).date()
            or credit != advance.amount_l2 or company_funds or own_voucher is not None
            or _advance_debit_code(rows) != advance.debit_account_code):
        raise _purchase_advance_unverified(order, "原采购与实际2241责任、发生日期或垫付明细不一致")
    return advance


def require_independent_purchase_return_source(db, account_id: int, order) -> None:
    """Ordinary returns cannot silently reduce a named personal obligation.

    A missing, ambiguous or reversed private-advance link is not evidence that
    the actual person has no claim. Reuse the original purchase/advance
    authority also used by cancellation and red invoice; leave a verified
    active advance to its formal correction flow, without guessing a refund.
    """
    advance = require_purchase_advance_source(db, account_id, order)
    if advance is not None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "该采购已有个人垫付明细，独立退货不能同步准确冲减按人债务；请核对偿还后正式更正",
            "purchase_order_id": order.id, "advance_id": advance.id,
        })


def get_active_purchase_advance_repayments(db, account_id: int, advance_id: int) -> int:
    """该垫付单当前挂着的活跃偿还分配明细数（归属真相源=分配明细，#305）"""
    return db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).count()


def ensure_purchase_advance_can_reverse(db, account_id: int, order) -> Optional[models.PersonalAdvance]:
    """冲红/取消个人垫付采购前：有未冲红偿还记录时阻止。

    2241 口径（快捷采购）防偿还凭证与采购冲红冲突导致 2241 双重借记；
    2202 口径（收件代付）防偿还凭证与其"借 2202 / 贷 2241"凭证红冲冲突。
    两种口径共用同一关联类型（purchase_order），取消/冲红语义保持对称。
    """
    # 此检查也在原采购凭证已冲红、正式关账子命令执行前调用。原凭证
    # 的有效性必须在父计划写入前由 require_purchase_advance_source 核验。
    advance = _purchase_advance_for_reversal(db, account_id, order)
    if advance is None:
        return None
    active_repayments = get_active_purchase_advance_repayments(db, account_id, advance.id)
    if active_repayments > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"采购单 #{order.id} 关联的垫付明细 {advance.advance_no} 有 {active_repayments} 笔未冲红偿还，请先冲红偿还记录再冲红采购",
                  "purchase_order_id": order.id, "advance_id": advance.id},
            ai_instruction=f"STOP_RETRYING. 先冲红垫付单 #{advance.id} 的全部偿还记录，再冲红或取消采购单 #{order.id}。",
        )
    return advance


def close_purchase_advance(db, account_id: int, order) -> Optional[models.PersonalAdvance]:
    """采购单终结时同步关账垫付明细，保持 2241/2202 余额与按人欠款一致。

    2241 口径（快捷采购）明细不过账，关账即可；
    2202 口径（收件代付）另有"借 2202 / 贷 2241"凭证，关账同时红冲该凭证，
    无自有凭证的明细经 reverse_journal 幂等跳过。
    """
    from finance_integration import reverse_journal
    advance = get_linked_purchase_advance(db, account_id, order.id)
    if advance and not advance.is_reversed:
        reverse_journal(db, account_id, EntityType.PERSONAL_ADVANCE.value, advance.id)
        advance.is_reversed = True
        advance.reversed_at = datetime.now()
        return advance
    return None


# ═══════════════════════════════════════════════════════════
# 个人垫付固定资产 — 明细与资产的关联
# ═══════════════════════════════════════════════════════════

def get_linked_asset_advance(db, account_id: int, asset_id: int):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == LINKED_ASSET_TYPE,
        models.PersonalAdvance.settled_entity_id == asset_id,
    ).first()


def _asset_journal_rows(db, account_id: int, asset_id: int):
    """读取资产采购凭证行；直接路由与采购路径两种来源逐一尝试。"""
    for source_type in (EntityType.FIXED_ASSET.value, EntityType.FIXED_ASSET_PURCHASE.value):
        rows = _posted_journal_rows(db, account_id, source_type, asset_id)
        if rows:
            return rows
    return None


def create_linked_asset_advance(db, account_id: int, asset, *, advancer_name: str,
                                description: str = ""):
    """为个人垫付建卡的固定资产生成垫付明细。

    明细不单独过账：2241 负债由资产采购凭证（贷 2241 价税合计）承载，
    明细只负责按人追溯与偿还台账。生成前核对凭证确已贷记 2241。
    """
    existing = get_linked_asset_advance(db, account_id, asset.id)
    if existing:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"固定资产 #{asset.id} 已有垫付明细 #{existing.id}（{existing.advance_no}），不能重复建单",
                  "fixed_asset_id": asset.id, "advance_id": existing.id},
            ai_instruction="STOP_RETRYING. 该资产已关联垫付明细，请直接偿还或删除资产同步关账。",
        )
    name = (advancer_name or "").strip()
    if not name:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人垫付建卡必须明确填写实际垫付人姓名"},
            ai_instruction="STOP_RETRYING. 请由用户提供实际垫付人，不得使用默认姓名。",
        )
    rows = _asset_journal_rows(db, account_id, asset.id)
    if not rows:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未找到固定资产 #{asset.id} 的已过账凭证，不能生成垫付明细"},
        )
    credit_2241 = sum((credit for code, _, credit in rows if code.startswith(OTHER_PAYABLES)), Decimal("0"))
    credit_cash = sum((credit for code, _, credit in rows if code.startswith((CASH_ON_HAND, BANK_DEPOSITS))), Decimal("0"))
    if credit_2241 <= 0 or credit_cash != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"固定资产 #{asset.id} 的凭证未按个人垫付贷记 2241（2241 贷方 {credit_2241}），不能生成垫付明细",
                  "fixed_asset_id": asset.id},
        )
    debit_code = _advance_debit_code(rows)
    if debit_code is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "LedgerAccount.code",
                  "field_label": "固定资产采购借方科目", "fixed_asset_id": asset.id},
        )
    return record_linked_advance(
        db, account_id, advancer_name=name,
        amount=credit_2241, advance_date=datetime.combine(asset.start_date_l1, datetime.min.time()),
        debit_account_code=debit_code,
        settled_entity_type=LINKED_ASSET_TYPE, settled_entity_id=asset.id,
        description=description or f"由固定资产 #{asset.id} 生成",
    )


def ensure_asset_advance_can_delete(db, account_id: int, asset_id: int) -> None:
    """删除个人垫付建卡的固定资产前：有未冲红偿还记录时阻止。

    偿还凭证借记 2241，资产删除关账明细后 2241 贷方仍在，先冲偿还再删资产。
    """
    advance = get_linked_asset_advance(db, account_id, asset_id)
    if not advance or advance.is_reversed:
        return
    # 归属真相源是分配明细（#305）：有活跃分配行即视为有未冲红偿还
    active_repayments = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance.id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).count()
    if active_repayments > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"固定资产 #{asset_id} 关联的垫付明细 {advance.advance_no} 有 {active_repayments} 笔未冲红偿还，请先冲红偿还记录再删除资产",
                  "fixed_asset_id": asset_id, "advance_id": advance.id},
            ai_instruction=f"STOP_RETRYING. 先冲红垫付单 #{advance.id} 的全部偿还记录，再删除固定资产 #{asset_id}。",
        )


def close_asset_advance(db, account_id: int, asset_id: int) -> Optional[models.PersonalAdvance]:
    """删除固定资产时同步关账垫付明细。

    明细无自有凭证（2241 由资产凭证承载），关账仅做台账标记；
    资产凭证本身的冲红仍由资产生命周期负责。
    """
    advance = get_linked_asset_advance(db, account_id, asset_id)
    if advance and not advance.is_reversed:
        advance.is_reversed = True
        advance.reversed_at = datetime.now()
        return advance
    return None
