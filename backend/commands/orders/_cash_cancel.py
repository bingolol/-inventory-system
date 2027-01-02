"""Order-parent orchestration for explicitly authorized cash reversals.

These helpers must remain in the caller's transaction; each actual reversal
is dispatched as its own declared receipt/payment child, so approval,
period, source, impact and rollback retain their normal formal boundaries.
Single-source reversal execution has no dependency back on this parent.
"""

import models
from enums import OrderCancelCashHandling
from operation_result import EntityType
from services.order_cancel_guard import (
    active_cancel_cash_records,
    ensure_order_cancel_allowed,
    require_order_cancel_cash_handling,
)
from services.payable_status import recalculate_payment_status
from services.receivable_status import recalculate_sale_order_status


def reverse_receipts(db, account_id: int, sale_order_id: int, *, operator: str) -> None:
    """冲销销售单关联的所有有效收款（直接挂订单的 + 经销项发票挂进来的），
    派发 ReverseReceipt 逐笔冲红凭证；已冲销的不重冲。"""

    from services.order_cancel_guard import (
        active_receipts_for_sale,
        ensure_cash_reversal_periods_open,
    )

    receipts = active_receipts_for_sale(db, account_id, sale_order_id)
    ensure_cash_reversal_periods_open(db, account_id, receipts, "收款", "receipt_date_l1")
    from commands.base import dispatch
    from commands.receipt_commands import ReverseReceipt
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
    """冲销采购单关联的所有有效付款，派发 ReversePayment 逐笔冲红凭证；
    已冲销的不重冲。"""

    from services.order_cancel_guard import (
        active_payments_for_purchase,
        ensure_cash_reversal_periods_open,
    )

    payments = active_payments_for_purchase(db, account_id, purchase_order_id)
    ensure_cash_reversal_periods_open(db, account_id, payments, "付款", "payment_date_l1")
    from commands.base import dispatch
    from commands.payment_commands import ReversePayment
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


def apply_order_cancel_cash(
    db, account_id: int, order, order_kind: str,
    cash_handling: str = OrderCancelCashHandling.REJECT, *, operator: str,
) -> int:
    """取消执行时的收付款处理：reject 拒绝；refund 逐笔冲销有效收付款。

    返回本次涉及的关联收付款笔数（refund 时为冲销前仍有效的笔数）。
    与取消本身同事务：后续任一步失败整体回滚，不留半笔记录。
    """
    handling = require_order_cancel_cash_handling(cash_handling)
    ensure_order_cancel_allowed(db, account_id, order, order_kind, handling)
    active_count = len(active_cancel_cash_records(db, account_id, order, order_kind))
    if handling != OrderCancelCashHandling.REFUND or active_count == 0:
        return active_count
    if order_kind == "sale":
        reverse_receipts(db, account_id, order.id, operator=operator)
    else:
        reverse_payments(db, account_id, order.id, operator=operator)
    return active_count
