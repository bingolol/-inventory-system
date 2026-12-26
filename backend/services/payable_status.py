"""费用/采购单的累计应付余额与付款状态。

付款状态由已过账的付款记录和关联垫付明细共同决定，禁止按单笔付款直接标记已付清；
采购单先按有效退货冲减原单总额（#477），状态与剩余金额统一走 services/settlement_status.py。
"""
from decimal import Decimal
from typing import Optional

from sqlalchemy import func

import models
from enums import PaymentMethod
from errors import BusinessError, ErrorCode
from services import expense_payment_allocations
from services.reversal_status import reversed_ids
from services.return_netting import effective_order_total
from services.settlement_status import derive_settlement
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from operation_result import EntityType

EXPENSE = EntityType.EXPENSE.value
PURCHASE_ORDER = EntityType.PURCHASE_ORDER.value

_ADVANCE_SETTLED_TYPES = {
    EXPENSE: ("expense_direct", EntityType.EXPENSE.value),
    PURCHASE_ORDER: (EntityType.PURCHASE_ORDER.value,),
}
_PAYMENT_TYPES = {
    EXPENSE: EntityType.EXPENSE.value,
    PURCHASE_ORDER: "purchase",
}


def get_entity(db, account_id: int, entity_type: str, entity_id: int):
    if entity_type == EXPENSE:
        return db.query(models.Expense).filter(
            models.Expense.id == entity_id,
            models.Expense.account_id == account_id,
        ).first()
    if entity_type == PURCHASE_ORDER:
        return db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == entity_id,
            models.PurchaseOrder.account_id == account_id,
        ).first()
    return None


def total_amount(entity, entity_type: str) -> Decimal:
    if entity_type == EXPENSE:
        return _d(entity.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
    return _d(entity.total_price_l1).quantize(Q2, rounding=ROUND_HALF_UP)


def paid_amount(db, account_id: int, entity_type: str, entity_id: int, through=None) -> Decimal:
    """净付款额：本类型付款记录（含冲红负数）加未冲红的关联垫付明细。

    费用付款若带分摊行，由分摊行逐张计入（含冲红镜像负数），主费用不再重复相加；
    没有分摊行的历史付款仍按 related_entity_id 计入。

    `through` 给出时只算付款日期早于该时点的记录：往来对账的期初余额问的是
    「截止期初日已付多少」，用全量累计会把期初之后的付款倒算进去。
    分摊行与垫付明细是期初口径之外的另一层归集，调用方传 through 时应自行
    确认这些路径是否参与（当前只有往来对账的订单口径使用，它不带分摊行）。
    """
    if entity_type == EXPENSE:
        direct_query = db.query(func.coalesce(func.sum(models.Payment.amount_l1), 0)).filter(
            models.Payment.account_id == account_id,
            models.Payment.payment_type == _PAYMENT_TYPES[EXPENSE],
            models.Payment.settled_entity_type == EXPENSE,
            models.Payment.settled_entity_id == entity_id,
            ~models.Payment.id.in_(expense_payment_allocations.payment_ids_with_allocations(account_id)),
        )
        if through is not None:
            direct_query = direct_query.filter(models.Payment.payment_date_l1 < through)
        direct = direct_query.scalar()
        payments = (_d(direct)
                    + expense_payment_allocations.allocated_amount(db, account_id, entity_id))
    else:
        payments_query = db.query(func.coalesce(func.sum(models.Payment.amount_l1), 0)).filter(
            models.Payment.account_id == account_id,
            models.Payment.payment_type == _PAYMENT_TYPES[entity_type],
            models.Payment.settled_entity_type == entity_type,
            models.Payment.settled_entity_id == entity_id,
        )
        if through is not None:
            payments_query = payments_query.filter(models.Payment.payment_date_l1 < through)
        payments = payments_query.scalar()
    settled_types = _ADVANCE_SETTLED_TYPES.get(entity_type, ())
    advances = Decimal("0")
    if settled_types:
        # 垫付金额按录入形态分两列且恰有一列非空（DB CHECK 担保）：取非空那一列求和
        advances_query = db.query(func.coalesce(func.sum(func.coalesce(
            models.PersonalAdvance.amount_l1, models.PersonalAdvance.amount_l2)), 0)).filter(
            models.PersonalAdvance.account_id == account_id,
            models.PersonalAdvance.settled_entity_type.in_(settled_types),
            models.PersonalAdvance.settled_entity_id == entity_id,
            models.PersonalAdvance.is_reversed == False,
        )
        if through is not None:
            advances_query = advances_query.filter(
                models.PersonalAdvance.advance_date_l1 < through)
        advances = _d(advances_query.scalar())
    return (_d(payments) + advances).quantize(Q2, rounding=ROUND_HALF_UP)


def snapshot(db, account_id: int, entity_type: str, entity_id: int) -> Optional[dict]:
    """应付快照：采购单先按有效退货冲减原单总额，再与累计已付比对（#477）。"""
    entity = get_entity(db, account_id, entity_type, entity_id)
    if entity is None:
        return None
    original_total = total_amount(entity, entity_type)
    paid = paid_amount(db, account_id, entity_type, entity_id)
    returned = Decimal("0.00")
    needs_review = False
    review_reason = None
    effective_total = original_total
    if entity_type == PURCHASE_ORDER:
        net = effective_order_total(db, account_id, entity, purchase=True,
                                    gross_total=original_total)
        returned = net["returned_amount"]
        needs_review = net["needs_review"]
        review_reason = net["review_reason"]
        effective_total = net["effective_total"]
    derived = derive_settlement(effective_total, paid, needs_review=needs_review)
    return {
        "total": derived["total"],
        "original_total": original_total,
        "returned_amount": returned,
        "paid": paid,
        "remaining": derived["remaining"],
        "status": derived["status"],
        "needs_review": needs_review,
        "review_reason": review_reason,
    }


def recalculate_payment_status(db, account_id: int, entity_type: str, entity_id: int) -> Optional[dict]:
    entity = get_entity(db, account_id, entity_type, entity_id)
    snap = snapshot(db, account_id, entity_type, entity_id)
    if entity is None or snap is None:
        return None
    entity.payment_status = snap["status"]
    if entity_type == EXPENSE:
        payment_ids = expense_payment_allocations.allocated_payment_ids(db, account_id, entity_id)
        direct_ids = [
            payment_id for (payment_id,) in db.query(models.Payment.id).filter(
                models.Payment.account_id == account_id,
                models.Payment.payment_type == _PAYMENT_TYPES[EXPENSE],
                models.Payment.settled_entity_type == EXPENSE,
                models.Payment.settled_entity_id == entity_id,
                models.Payment.amount_l1 > 0,
                ~models.Payment.id.in_(
                    expense_payment_allocations.payment_ids_with_allocations(account_id)),
            ).all()
        ]
        payment_ids = list(dict.fromkeys(payment_ids + direct_ids))
        positives = db.query(models.Payment).filter(
            models.Payment.id.in_(payment_ids),
            models.Payment.amount_l1 > 0,
        ).order_by(models.Payment.id.desc()).all() if payment_ids else []
        latest = None
        for candidate in positives:
            reversed_row = db.query(models.Payment.id).filter(
                models.Payment.account_id == account_id,
                models.Payment.amount_l1 < 0,
                models.Payment.description == f"冲销付款 #{candidate.id}",
            ).first()
            if reversed_row is None:
                latest = candidate
                break
        entity.payment_id = latest.id if latest else None
    return snap


def active_advance_for_entity(db, account_id: int, entity_type: str, entity_id: int):
    """找到该单据当前仍可偿还的垫付明细，用于引导走垫付偿还而不是新付款。"""
    settled_types = _ADVANCE_SETTLED_TYPES.get(entity_type, ())
    if settled_types:
        direct = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.account_id == account_id,
            models.PersonalAdvance.settled_entity_type.in_(settled_types),
            models.PersonalAdvance.settled_entity_id == entity_id,
            models.PersonalAdvance.is_reversed == False,
        ).order_by(models.PersonalAdvance.id.desc()).first()
        if direct:
            return direct
    payment_ids = [
        pid for (pid,) in db.query(models.Payment.id).filter(
            models.Payment.account_id == account_id,
            models.Payment.payment_type == _PAYMENT_TYPES[entity_type],
            models.Payment.settled_entity_type == entity_type,
            models.Payment.settled_entity_id == entity_id,
        ).all()
    ]
    if entity_type == EXPENSE:
        payment_ids = list(dict.fromkeys(
            expense_payment_allocations.allocated_payment_ids(db, account_id, entity_id)
            + payment_ids))
    if not payment_ids:
        return None
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.settled_entity_type == EntityType.PAYMENT.value,
        models.PersonalAdvance.settled_entity_id.in_(payment_ids),
        models.PersonalAdvance.is_reversed == False,
    ).order_by(models.PersonalAdvance.id.desc()).first()


def ensure_expense_payable(expense) -> None:
    """费用付款前的有效性检查（普通付款与分摊付款共用同一判据与文案）。

    已冲红费用不能再产生任何付款；拒绝必须发生在写付款/流水/凭证之前。
    """
    if getattr(expense, "is_reversed", False):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用 #{expense.id} 已冲红，不能付款（含分摊付款）",
                  "expense_id": expense.id},
            ai_instruction="STOP_RETRYING. 已冲红的费用不能再付款；请核对是否应重新登记费用。",
        )


def _pending_payment_item(payment, amount: Decimal) -> dict:
    return {
        "kind": "payment",
        "kind_label": "付款",
        "id": payment.id,
        "amount": str(_d(amount).quantize(Q2, rounding=ROUND_HALF_UP)),
        "date": (payment.payment_date_l1.strftime("%Y-%m-%d")
                 if payment.payment_date_l1 is not None else "日期未知"),
        "bank_account_id": payment.bank_account_id,
        "ui_entry": "资金流水页 → 付款记录 → 冲销",
        "mcp_tool": "reverse_payment",
    }


def active_payments_for_expense(db, account_id: int, expense_id: int) -> list[dict]:
    """该费用当前仍有效的付款（直接付款 + 分摊付款），返回仍需处理的资金清单。

    有效 = 正向金额行存在且没有冲销反向行；分摊付款按计入本费用的分摊行金额计。
    """
    direct_rows = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == _PAYMENT_TYPES[EXPENSE],
        models.Payment.settled_entity_type == EXPENSE,
        models.Payment.settled_entity_id == expense_id,
        models.Payment.amount_l1 > 0,
        ~models.Payment.id.in_(
            expense_payment_allocations.payment_ids_with_allocations(account_id)),
    ).order_by(models.Payment.id).all()
    allocation_rows = db.query(models.ExpensePaymentAllocation).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.expense_id == expense_id,
        models.ExpensePaymentAllocation.amount_l1 > 0,
    ).order_by(models.ExpensePaymentAllocation.id).all()
    allocation_payment_ids = [row.payment_id for row in allocation_rows]
    allocation_payments = {}
    if allocation_payment_ids:
        allocation_payments = {
            payment.id: payment for payment in db.query(models.Payment).filter(
                models.Payment.account_id == account_id,
                models.Payment.id.in_(allocation_payment_ids),
                models.Payment.amount_l1 > 0,
            ).all()
        }
    all_ids = [row.id for row in direct_rows] + list(allocation_payments)
    reversed_payment_ids = reversed_ids(db, models.Payment, account_id, all_ids)
    rows = []
    for payment in direct_rows:
        if payment.id not in reversed_payment_ids:
            rows.append((payment.payment_date_l1, payment.id,
                         payment, _d(payment.amount_l1)))
    for row in allocation_rows:
        payment = allocation_payments.get(row.payment_id)
        if payment is None or payment.id in reversed_payment_ids:
            continue
        rows.append((payment.payment_date_l1, payment.id, payment, _d(row.amount_l1)))
    rows.sort(key=lambda item: (item[0] is None,
                                item[0].isoformat() if item[0] is not None else "",
                                item[1]))
    return [_pending_payment_item(payment, amount)
            for _date, _id, payment, amount in rows]


def ensure_payment_within_remaining(db, account_id: int, entity_type: str, entity_id: int,
                                    amount, entity=None) -> dict:
    """付款前核对累计剩余应付；已付清或超额时阻断，避免重复凭证和 2241 虚增。"""
    snap = snapshot(db, account_id, entity_type, entity_id)
    if snap is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": entity_type, "order_id": entity_id})
    entity = entity or get_entity(db, account_id, entity_type, entity_id)
    if snap.get("needs_review"):
        raise BusinessError(
            code=ErrorCode.ORDER_SETTLEMENT_NEEDS_REVIEW,
            data={
                "order_type": "采购单" if entity_type == PURCHASE_ORDER else "费用单",
                "order_no": getattr(entity, "order_no", None) or f"#{entity_id}",
                "review_reason": snap.get("review_reason") or "退货证据不完整",
                "settlement_label": "应付",
                "original_total": str(snap["original_total"]),
                "action": "付款",
                "entity_type": entity_type, "entity_id": entity_id,
                "paid": str(snap["paid"]),
                "amount": str(_d(amount).quantize(Q2, rounding=ROUND_HALF_UP)),
            },
            ai_instruction="STOP_RETRYING. 该单据存在无法核对的退货证据，不能按原单总额继续付款；"
                           "请先核对退货单、红字发票和库存冲回流水，补齐可追溯退货依据。",
        )
    advance = active_advance_for_entity(db, account_id, entity_type, entity_id)
    if (getattr(entity, "payment_method", None) == PaymentMethod.PRIVATE_ADVANCE
            and not advance and snap["remaining"] > 0):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"该单据按个人垫付入账但缺少垫付明细（剩余应付 {snap['remaining']} 元），请先补建垫付明细再偿还",
                  "entity_type": entity_type, "entity_id": entity_id, **snap},
            ai_instruction="STOP_RETRYING. 先用垫付补建入口生成垫付明细，再走垫付偿还；不要按普通付款新挂负债。",
        )
    if snap["remaining"] <= 0:
        hint = (f"；如为偿还个人垫付，请登记垫付单 #{advance.id} 的偿还"
                if advance else "")
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"该单据已付清，剩余应付 0 元{hint}",
                  "entity_type": entity_type, "entity_id": entity_id,
                  "total": str(snap["total"]), "paid": str(snap["paid"]),
                  "original_total": str(snap["original_total"]),
                  "returned_amount": str(snap["returned_amount"]),
                  "remaining": "0.00", "amount": str(_d(amount).quantize(Q2, rounding=ROUND_HALF_UP)),
                  **({"advance_id": advance.id} if advance else {})},
            ai_instruction=("STOP_RETRYING. 该单据已无应付；如为偿还个人垫付，请通过垫付明细偿还接口处理，不要再生成采购/费用付款。"
                            if advance else "STOP_RETRYING. 该单据已付清，不能再次付款。"),
        )
    if _d(amount) > snap["remaining"]:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款金额 {_d(amount).quantize(Q2, rounding=ROUND_HALF_UP)} 超过剩余应付 {snap['remaining']} 元；请先核实是否属于其他单据、预付款或重复付款",
                  "entity_type": entity_type, "entity_id": entity_id,
                  "total": str(snap["total"]), "paid": str(snap["paid"]),
                  "original_total": str(snap["original_total"]),
                  "returned_amount": str(snap["returned_amount"]),
                  "remaining": str(snap["remaining"]), "amount": str(_d(amount).quantize(Q2, rounding=ROUND_HALF_UP))},
            ai_instruction="STOP_RETRYING. 不得把其他单据、预付款或重复付款直接挂到本单据；先与用户核实归属。",
        )
    return snap
