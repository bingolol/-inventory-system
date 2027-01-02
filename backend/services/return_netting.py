"""订单有效退货净额（#477）：按可追溯的有效退货冲减原单总额。

可追溯的订单冲减有三种来源：
1. 已过账的退货单（SaleReturn / PurchaseReturn，total_with_tax_l1 即退货含税额）；
2. 红字发票实物退货：ReturnAllocation.return_type=invoice 指向的红票，取其价税合计绝对值；
3. 已记账红票折让：不应有实物退货分摊，须原蓝票、原订单和同账实际往来凭证证明。

只有退货分摊记录、库存冲回流水，却找不到可追溯的退货单或红票时，
退货金额无法核对：返回 needs_review=True，不按原单总额兜底。
"""
from datetime import datetime, time
from decimal import Decimal

from sqlalchemy import or_

import models
from enums import InvoiceDirection
from operation_result import EntityType
from services.accounting_periods import get_ledger
from services.red_invoice import posted_order_allowances
from utils import Q2, end_of_day, to_decimal
from utils.price import ROUND_HALF_UP


def _q(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _result(gross: Decimal, returned: Decimal, reasons: list, *, needs_review: bool) -> dict:
    if needs_review:
        return {
            "gross_total": gross,
            "returned_amount": returned,
            "effective_total": None,
            "needs_review": True,
            "review_reason": "；".join(dict.fromkeys(reasons)),
        }
    return {
        "gross_total": gross,
        "returned_amount": returned,
        "effective_total": (gross - returned).quantize(Q2, rounding=ROUND_HALF_UP),
        "needs_review": False,
        "review_reason": None,
    }


def effective_order_total(db, account_id: int, order, *, purchase: bool,
                          gross_total: Decimal, as_of=None) -> dict:
    """返回订单扣除有效退货后的应结总额；退货证据不完整时标记待核。

    gross_total 由调用方按各自真相源口径取原单价税合计，这里不重复兜底。
    as_of 非空时只计截止日（含）之前的退货单、退货分摊与库存冲回流水，
    与独立核对按截止日回看的口径一致；为 None 时按当前全量退货计算。
    """
    order_type = (EntityType.PURCHASE_ORDER.value if purchase
                  else EntityType.SALE_ORDER.value)
    return_kind = (EntityType.PURCHASE_RETURN.value if purchase
                   else EntityType.SALE_RETURN.value)
    doc_model = models.PurchaseReturn if purchase else models.SaleReturn
    red_direction = InvoiceDirection.IN if purchase else InvoiceDirection.OUT
    gross = _q(gross_total)
    cutoff_dt = end_of_day(datetime.combine(as_of, time.min)) if as_of else None

    ledger = get_ledger(db, account_id)
    documents = []
    if ledger is not None:
        doc_query = db.query(doc_model).filter(
            doc_model.ledger_id == ledger.id,
            doc_model.original_order_id == order.id,
        )
        if cutoff_dt is not None:
            doc_query = doc_query.filter(doc_model.return_date_l1 <= cutoff_dt)
        documents = doc_query.order_by(doc_model.id).all()
    alloc_query = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order.id,
    )
    if as_of is not None:
        alloc_query = alloc_query.filter(models.ReturnAllocation.return_date <= as_of)
    allocations = alloc_query.order_by(models.ReturnAllocation.id).all()
    move_query = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == f"{order_type}_reversal",
        models.StockMove.ref_source_id == order.id,
    )
    if cutoff_dt is not None:
        move_query = move_query.filter(or_(
            models.StockMove.move_date_l1.is_(None),
            models.StockMove.move_date_l1 <= cutoff_dt,
        ))
    reversal_moves = move_query.order_by(models.StockMove.id).all()

    allowances = posted_order_allowances(db, account_id, order, purchase=purchase, as_of=as_of)
    allowance_ids = {source.invoice_id for source in allowances}
    if not documents and not allocations and not reversal_moves and not allowances:
        return _result(gross, Decimal("0.00"), [], needs_review=False)

    reasons = []
    returned = Decimal("0")
    doc_ids = set()
    for doc in documents:
        doc_ids.add(doc.id)
        label = getattr(doc, "return_no", None) or f"#{doc.id}"
        if (doc.status or "") != "posted":
            reasons.append(f"退货单 {label} 未过账")
            continue
        if doc.total_with_tax_l1 is None:
            reasons.append(f"退货单 {label} 缺少含税金额")
            continue
        amount = _q(doc.total_with_tax_l1)
        if amount <= 0:
            reasons.append(f"退货单 {label} 金额不大于 0")
            continue
        returned += amount

    red_ids = set()
    for alloc in allocations:
        if alloc.return_type == return_kind:
            if alloc.return_id not in doc_ids:
                reasons.append(f"退货分摊记录 #{alloc.id} 对应的退货单不存在")
        elif alloc.return_type == EntityType.INVOICE.value:
            if alloc.return_id in allowance_ids:
                reasons.append(f"折让红票 #{alloc.return_id} 不应含实物退货分摊，须核对")
                continue
            if alloc.return_id in red_ids:
                continue
            red_ids.add(alloc.return_id)
            invoice = db.query(models.Invoice).filter(
                models.Invoice.id == alloc.return_id,
                models.Invoice.account_id == account_id,
            ).first()
            if (invoice is None or not invoice.is_red_invoice
                    or invoice.direction != red_direction
                    or invoice.amount_with_tax_l1 is None):
                reasons.append(f"退货分摊记录 #{alloc.id} 对应的红字发票不存在或金额缺失")
                continue
            amount = abs(_q(invoice.amount_with_tax_l1))
            if amount <= 0:
                reasons.append(f"红字发票 {invoice.invoice_no} 退货金额不大于 0")
                continue
            returned += amount
        else:
            reasons.append(f"退货分摊记录 #{alloc.id} 来源类型无法识别")

    for source in allowances:
        if source.amount is None:
            reasons.append(f"折让红票 {source.invoice_no} 缺唯一同账原单和实际往来凭证依据")
        else:
            returned += source.amount

    for move in reversal_moves:
        if move.cause_source_type == return_kind and move.cause_source_id in doc_ids:
            continue
        if (move.cause_source_type == EntityType.INVOICE.value
                and move.cause_source_id in red_ids):
            continue
        reasons.append("存在无法对应退货单或红字发票的库存冲回流水")
        break

    returned = returned.quantize(Q2, rounding=ROUND_HALF_UP)
    if returned > gross:
        reasons.append(f"累计退货金额 {returned} 超过原单总额 {gross}")
    return _result(gross, returned, reasons, needs_review=bool(reasons))
