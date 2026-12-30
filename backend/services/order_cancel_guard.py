"""带有效收付款或有效退货的单据取消守卫与收付款处理（#462 / #466 / #476 / #477 / BR-6）。

整单取消会按原单数量回退库存并冲红订单凭证，但不会逐笔冲红收款/付款凭证，
也不会扣除已经过账的退货。取消前先做只读检查：
- 销售单还有未冲销的有效收款、采购单还有未冲销的有效付款：默认（reject）拒绝取消，
  列出关联款项与冲销入口，用户须先单独冲销再取消；用户显式确认已实际退款（refund）时，
  取消时复用单笔红冲逐笔冲销关联收付款（负数收付款 + 反向银行流水 + 冲红原收付款凭证
  + 释放核销），结果与「先逐笔冲销再取消」一致，已冲销的不重冲；系统不因取消推断钱已
  退回，也不自动把款项转预收/预付；
- 单据已有有效退货（部分或全部，含退货单与红字发票实物退货）：拒绝取消；部分退货提示
  未退部分按退货流程处理，全部退货提示不能再整单取消。

有效收付款的判据与 reversal_ops.reverse_single_receipt / reverse_single_payment 的
幂等键一致：正向金额行存在，且没有同账本、金额为负、描述为「冲销收款/付款 #id」的冲销行。

有效退货的判据（任一成立即视为已有退货）：
- 本单关联的退货单（销售 SaleReturn / 采购 PurchaseReturn）；
- 本单的退货分摊记录 ReturnAllocation（覆盖退货单、红字发票按行退货与无行部分冲红）；
- 本单关联的部分冲回库存流水（ref_source_id 指向本单；覆盖无分摊记录的历史数据）。
"""

from collections import defaultdict
from decimal import Decimal

from sqlalchemy.orm import selectinload

import models
from enums import (
    InvoiceDirection,
    OrderCancelCashHandling,
    ORDER_CANCEL_CASH_HANDLING_VALUES,
    RelatedDocumentKind,
)
from errors import BusinessError, ErrorCode, legal_values_text
from operation_result import EntityType
from services.accounting_periods import get_ledger, is_period_closed, period_label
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
        "kind": EntityType.RECEIPT.value,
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
        "kind": EntityType.PAYMENT.value,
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


def _raise_cancel_blocked(order, order_type: str, kind_label: str, related: list,
                          *, order_no: str | None = None) -> None:
    raise BusinessError(
        code=ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS,
        data={
            "order_type": order_type,
            "order_id": order.id,
            "order_no": order.order_no if order_no is None else order_no,
            "kind_label": kind_label,
            "count": len(related),
            "related": related,
            "related_summary": "、".join(_related_text(item) for item in related),
        },
        action_data={"related": related},
    )


_RETURN_ENTRY = {
    "sale": "助手 return_sale_order；已开票可在网页：发票管理 → 红字发票 → 实物退货",
    "purchase": "助手 return_purchase_order；已开票可在网页：发票管理 → 红字发票 → 实物退货",
}
_RETURN_TOOL = {"sale": "return_sale_order", "purchase": "return_purchase_order"}


def _load_return_evidence(db, account_id: int, order, order_kind: str):
    """读取本单的有效退货证据：退货单、退货分摊记录、部分冲回库存流水。"""
    order_type = (EntityType.SALE_ORDER.value if order_kind == "sale"
                  else EntityType.PURCHASE_ORDER.value)
    allocations = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order.id,
    ).order_by(models.ReturnAllocation.id).all()
    reversal_moves = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == f"{order_type}_reversal",
        models.StockMove.ref_source_id == order.id,
    ).order_by(models.StockMove.id).all()
    ledger = get_ledger(db, account_id)
    documents = []
    if ledger is not None:
        if order_kind == "sale":
            documents = db.query(models.SaleReturn).options(
                selectinload(models.SaleReturn.items)
            ).filter_by(
                ledger_id=ledger.id, original_order_id=order.id
            ).order_by(models.SaleReturn.id).all()
        else:
            documents = db.query(models.PurchaseReturn).filter_by(
                ledger_id=ledger.id, original_order_id=order.id
            ).order_by(models.PurchaseReturn.id).all()
    return documents, allocations, reversal_moves


def _return_totals(order, order_kind: str, documents, allocations, reversal_moves):
    """按原单明细汇总原数量与累计已退数量；每个商品只取一种口径，避免重复计数。"""
    by_product = defaultdict(Decimal)
    for row in allocations:
        by_product[row.product_id] += to_decimal(row.quantity)
    move_by_product = defaultdict(Decimal)
    for row in reversal_moves:
        move_by_product[row.product_id] += abs(to_decimal(row.quantity_l1))
    doc_by_product = defaultdict(Decimal)
    if order_kind == "sale":
        for doc in documents:
            for item in doc.items:
                doc_by_product[item.product_id] += to_decimal(item.quantity_l1)

    original = defaultdict(Decimal)
    for item in order.items:
        original[item.product_id] += to_decimal(item.quantity_l1)

    returned_total = Decimal("0")
    for product_id in original:
        if by_product[product_id] > 0:
            returned_total += by_product[product_id]
        elif move_by_product[product_id] > 0:
            returned_total += move_by_product[product_id]
        else:
            returned_total += doc_by_product[product_id]
    return sum(original.values(), Decimal("0")), returned_total


def _return_records(db, account_id: int, order_kind: str, documents, allocations, reversal_moves):
    """把退货证据整理成可回查的记录列表（类型、主键、单号、日期、数量、金额）。"""
    records = []
    if order_kind == "sale":
        for doc in documents:
            quantity = sum((to_decimal(item.quantity_l1) for item in doc.items), Decimal("0"))
            records.append({
                "kind": EntityType.SALE_RETURN.value,
                "kind_label": "销售退货单",
                "id": doc.id,
                "no": doc.return_no,
                "date": _day(doc.return_date_l1),
                "quantity": int(quantity),
                "amount": _money(doc.total_with_tax_l1),
            })
    else:
        qty_by_return = defaultdict(Decimal)
        for row in allocations:
            if row.return_type == EntityType.PURCHASE_RETURN.value:
                qty_by_return[row.return_id] += to_decimal(row.quantity)
        for doc in documents:
            records.append({
                "kind": EntityType.PURCHASE_RETURN.value,
                "kind_label": "采购退货单",
                "id": doc.id,
                "no": doc.return_no,
                "date": _day(doc.return_date_l1),
                "quantity": int(qty_by_return[doc.id]),
                "amount": _money(doc.total_with_tax_l1),
            })
    invoice_qty = defaultdict(Decimal)
    for row in allocations:
        if row.return_type == EntityType.INVOICE.value:
            invoice_qty[row.return_id] += to_decimal(row.quantity)
    for invoice_id in sorted(invoice_qty):
        invoice = db.query(models.Invoice).filter(
            models.Invoice.id == invoice_id,
            models.Invoice.account_id == account_id,
        ).first()
        record = {
            "kind": EntityType.INVOICE.value,
            "kind_label": "红字发票",
            "id": invoice_id,
            # 红字发票日期只取入账日期（记账真相源），缺值保持 None，不换用开票日期顶替
            "no": invoice.invoice_no if invoice is not None else None,
            "date": _day(invoice.booked_date_l1) if invoice is not None else None,
            "quantity": int(invoice_qty[invoice_id]),
            "amount": None,
        }
        if invoice is None:
            record["missing"] = True
            record["missing_reason"] = f"红字发票 #{invoice_id} 不存在或不属于当前账本"
        records.append(record)
    if not records and allocations:
        records.append({
            "kind": RelatedDocumentKind.RETURN_ALLOCATION,
            "kind_label": "退货分摊记录",
            "id": allocations[0].id,
            "no": "",
            "date": _day(allocations[0].return_date),
            "quantity": int(sum((to_decimal(row.quantity) for row in allocations), Decimal("0"))),
            "amount": None,
        })
    if not records and reversal_moves:
        records.append({
            "kind": RelatedDocumentKind.STOCK_REVERSAL,
            "kind_label": "历史退货冲回流水",
            "id": reversal_moves[0].id,
            "no": "",
            "date": _day(reversal_moves[0].move_date_l1),
            "quantity": int(sum((abs(to_decimal(row.quantity_l1)) for row in reversal_moves),
                                Decimal("0"))),
            "amount": None,
        })
    return records


def _return_record_text(record: dict) -> str:
    name = (f"{record['kind_label']} {record['no']}" if record["no"]
            else f"{record['kind_label']} #{record['id']}")
    if record.get("missing"):
        name = f"{name}（缺失）"
    detail = [record["date"] or "日期未知", f"{record['quantity']} 件"]
    if record["amount"] is not None:
        detail.append(f"{record['amount']} 元")
    return f"{name}（{'，'.join(detail)}）"


def _ensure_no_returns(db, account_id: int, order, order_kind: str) -> None:
    documents, allocations, reversal_moves = _load_return_evidence(
        db, account_id, order, order_kind)
    if not documents and not allocations and not reversal_moves:
        return
    original_total, returned_total = _return_totals(
        order, order_kind, documents, allocations, reversal_moves)
    remaining_total = original_total - returned_total
    records = _return_records(
        db, account_id, order_kind, documents, allocations, reversal_moves)
    data = {
        "order_type": "销售单" if order_kind == "sale" else "采购单",
        "order_id": order.id,
        "order_no": order.order_no,
        "original_quantity": int(original_total),
        "returned_quantity": int(returned_total),
        "remaining_quantity": int(remaining_total),
        "return_summary": "、".join(_return_record_text(record) for record in records),
        "return_entry": _RETURN_ENTRY[order_kind],
        "mcp_tool": _RETURN_TOOL[order_kind],
        "returns": records,
    }
    code = (ErrorCode.ORDER_CANCEL_FULLY_RETURNED if remaining_total <= 0
            else ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS)
    raise BusinessError(code=code, data=data, action_data={"returns": records})


def require_order_cancel_cash_handling(value) -> str:
    """规范化并校验取消时的收付款处理口径；None/空串按默认 reject 处理。"""
    if value is None or value == "":
        return OrderCancelCashHandling.REJECT
    if value not in ORDER_CANCEL_CASH_HANDLING_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"未知的取消收付款处理方式: {value}，合法值："
                f"{legal_values_text(ORDER_CANCEL_CASH_HANDLING_VALUES)}"
            )},
        )
    return value


def reverse_expense_payments(db, account_id: int, expense, cash_handling: str, *, operator: str) -> list[int]:
    """仅联动直接付款。调用方已拦截涉及其他费用的分摊付款。"""
    from commands.base import dispatch
    from commands.cash_commands import ReversePayment
    from services.payable_status import active_payments_for_expense

    handling = require_order_cancel_cash_handling(cash_handling)
    related = active_payments_for_expense(db, account_id, expense.id)
    if not related:
        return []
    if handling != OrderCancelCashHandling.REFUND:
        _raise_cancel_blocked(expense, "费用单", "付款", related, order_no=f"#{expense.id}")

    ids = [item["id"] for item in related]
    payments = db.query(models.Payment).filter(
        models.Payment.account_id == account_id, models.Payment.id.in_(ids),
    ).all()
    ensure_cash_reversal_periods_open(db, account_id, payments, "付款", "payment_date_l1")
    if len(payments) != len(ids):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "关联付款已变化，请刷新费用列表后重新操作"})
    for payment_id in ids:
        result = dispatch(ReversePayment(account_id=account_id,operator=operator,payment_id=payment_id),db)
        if not result.get("reversal_id"):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"付款 #{payment_id} 无法冲销，费用未删除"})
    return ids


def _active_cash_records(db, account_id: int, order, order_kind: str):
    if order_kind == "sale":
        return active_receipts_for_sale(db, account_id, order.id)
    if order_kind == "purchase":
        return active_payments_for_purchase(db, account_id, order.id)
    raise ValueError(f"未知订单类型: {order_kind}")


def _ensure_write_period_open(
    db, account_id: int, date_value, action: str, *, order_id: int | None = None,
) -> None:
    """实际写入月份已月结时整单拒绝（#487 / #464 期间锁）。

    业务日期是真相源字段，缺失即数据异常，显式报错不静默放行。
    """
    if date_value is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "business_date", "action": action,
                  "details": f"{action}缺少业务日期，无法核对写入月份是否已月结"},
        )
    if not is_period_closed(db, account_id, date_value):
        return
    label = period_label(date_value)
    data = {"period": label, "action": action, "business_date": label}
    if order_id is not None:
        data["order_id"] = order_id
    raise BusinessError(code=ErrorCode.PERIOD_CLOSED, data=data)


def _ensure_cancel_write_periods_open(
    db, account_id: int, order, order_kind: str, records,
) -> None:
    """refund 口径的实际写入月份核对（#487 / #464 期间锁）。

    取消按原单日期冲红订单、按原收付款日期逐笔冲红收付款；命令闸门只按声明的订单日期
    核对，收付款所在月份已月结时仍会被改写。执行前核对全部实际写入月份
    （订单原月 + 每笔将被冲销收付款的原日期所在月），任一已月结即整单拒绝。
    """
    order_date = order.sale_date_l1 if order_kind == "sale" else order.purchase_date_l1
    cash_action = "取消订单时红冲收款" if order_kind == "sale" else "取消订单时红冲付款"
    _ensure_write_period_open(db, account_id, order_date, "取消订单", order_id=order.id)
    for record in records:
        date_value = record.receipt_date_l1 if order_kind == "sale" else record.payment_date_l1
        _ensure_write_period_open(db, account_id, date_value, cash_action, order_id=order.id)


def ensure_cash_reversal_periods_open(
    db, account_id: int, records, label: str, date_attr: str,
) -> None:
    """批量冲销逐笔按原收付款日期入账：任一原日期所在月份已月结即整批拒绝（#487）。

    取消与红票级联都走批量逐笔冲销；命令闸门只核对各自声明的日期，
    这里在写入前核对每笔收付款的实际入账月份，避免改写已月结月份。
    """
    for record in records:
        date_value = getattr(record, date_attr)
        _ensure_write_period_open(db, account_id, date_value, f"红冲{label}")


def ensure_order_cancel_allowed(
    db, account_id: int, order, order_kind: str,
    cash_handling: str = OrderCancelCashHandling.REJECT,
) -> None:
    """取消前检查：reject 口径下仍有有效收付款时拒绝并列出关联款项与处理入口；
    已有有效退货时一律拒绝整单取消（refund 口径不豁免退货限制）；
    refund 口径核对全部实际写入月份，任一已月结即整单拒绝（#487）。

    order_kind: "sale" | "purchase"。只读检查，不写库；拒绝时调用方事务整体回滚。
    refund 口径显式表示用户已确认实际退款，由 apply_order_cancel_cash 在取消时逐笔冲销。
    """
    handling = require_order_cancel_cash_handling(cash_handling)
    records = _active_cash_records(db, account_id, order, order_kind)
    if handling != OrderCancelCashHandling.REFUND:
        if records:
            if order_kind == "sale":
                _raise_cancel_blocked(
                    order, "销售单", "收款", [_receipt_related(row) for row in records])
            else:
                _raise_cancel_blocked(
                    order, "采购单", "付款", [_payment_related(row) for row in records])
    _ensure_no_returns(db, account_id, order, order_kind)
    if handling == OrderCancelCashHandling.REFUND:
        _ensure_cancel_write_periods_open(db, account_id, order, order_kind, records)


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
    active_count = len(_active_cash_records(db, account_id, order, order_kind))
    if handling != OrderCancelCashHandling.REFUND or active_count == 0:
        return active_count
    from commands.reversal_ops import reverse_payments, reverse_receipts
    if order_kind == "sale":
        reverse_receipts(db, account_id, order.id, operator=operator)
    else:
        reverse_payments(db, account_id, order.id, operator=operator)
    return active_count
