"""带有效收付款的单据取消守卫（#462 / BR-6）。

整单取消会回退库存并冲红订单凭证，但不会逐笔冲红收款/付款凭证。
只要销售单还有未冲销的有效收款、采购单还有未冲销的有效付款，就直接拒绝取消，
在错误里列出关联款项与冲销入口；用户须先单独冲销关联收付款，再取消订单。

有效收付款的判据与 reversal_ops.reverse_single_receipt / reverse_single_payment 的
幂等键一致：正向金额行存在，且没有同账本、金额为负、描述为「冲销收款/付款 #id」的冲销行。
"""

import models
from enums import InvoiceDirection
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP

_RECEIPT_REVERSAL_PREFIX = "冲销收款 #"
_PAYMENT_REVERSAL_PREFIX = "冲销付款 #"


def _is_reversed(db, model, account_id: int, original_id: int, prefix: str) -> bool:
    return db.query(model.id).filter(
        model.account_id == account_id,
        model.amount_l1 < 0,
        model.description == f"{prefix}{original_id}",
    ).first() is not None


def active_receipts_for_sale(db, account_id: int, sale_order_id: int):
    """销售单当前仍有效的收款：直接挂订单的 + 经关联销项发票挂进来的。"""
    direct = db.query(models.Receipt).filter(
        models.Receipt.account_id == account_id,
        models.Receipt.settled_entity_type == EntityType.SALE_ORDER.value,
        models.Receipt.settled_entity_id == sale_order_id,
        models.Receipt.amount_l1 > 0,
    ).order_by(models.Receipt.id).all()

    invoice_ids = [row[0] for row in db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
        models.Invoice.related_order_id == sale_order_id,
        models.Invoice.direction == InvoiceDirection.OUT,
    ).all()]
    via_invoice = []
    if invoice_ids:
        via_invoice = db.query(models.Receipt).filter(
            models.Receipt.account_id == account_id,
            models.Receipt.settled_entity_type == EntityType.INVOICE.value,
            models.Receipt.settled_entity_id.in_(invoice_ids),
            models.Receipt.amount_l1 > 0,
        ).order_by(models.Receipt.id).all()

    return [
        receipt for receipt in [*direct, *via_invoice]
        if not _is_reversed(db, models.Receipt, account_id, receipt.id, _RECEIPT_REVERSAL_PREFIX)
    ]


def active_payments_for_purchase(db, account_id: int, purchase_order_id: int):
    """采购单当前仍有效的付款（排除已冲销的原付款行）。"""
    rows = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.settled_entity_type == EntityType.PURCHASE_ORDER.value,
        models.Payment.settled_entity_id == purchase_order_id,
        models.Payment.amount_l1 > 0,
    ).order_by(models.Payment.id).all()
    return [
        payment for payment in rows
        if not _is_reversed(db, models.Payment, account_id, payment.id, _PAYMENT_REVERSAL_PREFIX)
    ]


def _money(value) -> str:
    return str(to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP))


def _day(value) -> str:
    return value.strftime("%Y-%m-%d") if value is not None else "日期未知"


def _receipt_related(receipt) -> dict:
    return {
        "kind": "receipt",
        "kind_label": "收款",
        "id": receipt.id,
        "amount": _money(receipt.amount_l1),
        "date": _day(receipt.receipt_date_l1),
        "bank_account_id": receipt.bank_account_id,
        "ui_entry": "资金流水页 → 收款记录 → 冲销",
        "mcp_tool": "reverse_receipt",
    }


def _payment_related(payment) -> dict:
    return {
        "kind": "payment",
        "kind_label": "付款",
        "id": payment.id,
        "amount": _money(payment.amount_l1),
        "date": _day(payment.payment_date_l1),
        "bank_account_id": payment.bank_account_id,
        "ui_entry": "资金流水页 → 付款记录 → 冲销",
        "mcp_tool": "reverse_payment",
    }


def _related_text(item: dict) -> str:
    return (
        f"{item['kind_label']} #{item['id']}（{item['date']}，{item['amount']} 元，"
        f"处理入口：{item['ui_entry']}，或助手 {item['mcp_tool']}）"
    )


def _raise_cancel_blocked(order, order_type: str, kind_label: str, related: list) -> None:
    raise BusinessError(
        code=ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS,
        data={
            "order_type": order_type,
            "order_id": order.id,
            "order_no": order.order_no,
            "kind_label": kind_label,
            "count": len(related),
            "related": related,
            "related_summary": "、".join(_related_text(item) for item in related),
        },
        action_data={"related": related},
    )


def ensure_order_cancel_allowed(db, account_id: int, order, order_kind: str) -> None:
    """取消前检查：仍有有效收付款时拒绝，并列出关联款项与处理入口。

    order_kind: "sale" | "purchase"。只读检查，不写库；拒绝时调用方事务整体回滚。
    """
    if order_kind == "sale":
        receipts = active_receipts_for_sale(db, account_id, order.id)
        if receipts:
            _raise_cancel_blocked(
                order, "销售单", "收款", [_receipt_related(row) for row in receipts])
        return
    if order_kind == "purchase":
        payments = active_payments_for_purchase(db, account_id, order.id)
        if payments:
            _raise_cancel_blocked(
                order, "采购单", "付款", [_payment_related(row) for row in payments])
        return
    raise ValueError(f"未知订单类型: {order_kind}")
