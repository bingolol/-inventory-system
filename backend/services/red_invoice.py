"""红字发票行级校验：逐行金额、原蓝票行关联、累计红冲上限、待核状态。"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

import models
from domain.line_tax import LineTax, summarize_lines
from errors import BusinessError, ErrorCode
from services.accounting_periods import get_ledger, is_period_closed, period_label
from utils import Q2
from utils.price import HALF_CENT_THRESHOLD, MONEY_TOLERANCE
from operation_result import EntityType
from enums import (AccountMoveState, CHANGE_TYPES_NEEDING_CHANGE_DATE, InvoiceChangeType, InvoiceDirection, RED_INVOICE_CHANGE_TYPES)


CERTIFIED_INPUT_REVIEW_REASON = "原进项发票已认证/抵扣，红冲前需核对税务状态"

RED_LINE_EXEMPT_ORDER_TYPES = (EntityType.FIXED_ASSET.value, EntityType.EXPENSE.value)


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def sale_original_cost(db, account_id, order, item):
    move = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == EntityType.SALE_ORDER.value,
        models.StockMove.source_id == order.id,
        models.StockMove.product_id == item.product_id,
        models.StockMove.quantity_l1 < 0,
    ).order_by(models.StockMove.id).first()
    if move:
        return abs(_d(move.total_cost_l2))
    order_item = next((it for it in order.items if it.product_id == item.product_id), None)
    if order_item and order_item.unit_cost_l2 is not None:
        return (abs(_d(order_item.unit_cost_l2)) * abs(_d(order_item.quantity_l1))).quantize(Q2, rounding=ROUND_HALF_UP)
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"找不到原销售锁定成本: 商品 {item.product_id}"},
    )

def _q(value) -> Decimal:
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _as_date(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def related_order(db: Session, account_id: int, invoice):
    if invoice.related_order_type == EntityType.PURCHASE_ORDER.value and invoice.related_order_id:
        return db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == invoice.related_order_id,
            models.PurchaseOrder.account_id == account_id,
        ).first()
    if invoice.related_order_type == EntityType.SALE_ORDER.value and invoice.related_order_id:
        return db.query(models.SaleOrder).filter(
            models.SaleOrder.id == invoice.related_order_id,
            models.SaleOrder.account_id == account_id,
        ).first()
    return None


def require_red_invoice_order_link(original_invoice, order_type, order_id):
    """A red invoice may omit its redundant business link, never select a different original.

    The reference is optional evidence; the actual original blue invoice remains
    the sole authority for the business document that a red invoice can affect.
    """
    if original_invoice.is_red_invoice is not False:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "红字发票必须指向实际原蓝票，不能以另一张红票为原件。"})
    if order_type is None and order_id is None:
        return
    if (not order_type or type(order_id) is not int or order_id <= 0
            or (order_type, order_id) != (original_invoice.related_order_type, original_invoice.related_order_id)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "红字发票附带的业务关联必须与实际原蓝票的原单类型及编号完全一致；不能关联其他单据。",
            "original_invoice_id": original_invoice.id,
        })


@dataclass(frozen=True)
class PostedOrderAllowance:
    invoice_id: int
    invoice_no: str
    booked_date: date
    amount: Decimal | None


def _posted_control_amount(db, ledger_id, *, source_type, source_id, move_type, day,
                           control, partner_id, partner_type, debit, amount, as_of):
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount

    if day is None or amount is None or amount <= 0 or partner_id is None:
        return None
    moves = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type=source_type, source_id=source_id,
        state=AccountMoveState.POSTED, is_reversal=False,
    ).all()
    if len(moves) != 1 or moves[0].move_type != move_type or moves[0].date_l1 != day:
        return None
    reversal = db.query(AccountMove.id).filter_by(
        reversed_entry_id=moves[0].id, is_reversal=True, state=AccountMoveState.POSTED,
    )
    if as_of is not None:
        reversal = reversal.filter(or_(AccountMove.date_l1.is_(None), AccountMove.date_l1 <= as_of))
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == moves[0].id, LedgerAccount.code == control).all()
    if len(lines) != 1 or reversal.first():
        return None
    line, subject = lines[0]
    actual, opposite = (line.debit_l2, line.credit_l2) if debit else (line.credit_l2, line.debit_l2)
    if (subject.ledger_id != ledger_id or line.partner_id != partner_id
            or line.partner_type != partner_type or opposite != 0 or actual != amount):
        return None
    return actual


def posted_order_allowances(db: Session, account_id: int, order, *, purchase: bool,
                            as_of: date | None = None) -> tuple[PostedOrderAllowance, ...]:
    """Posted zero-quantity red adjustments belonging to this actual original order.

    A booked red allowance has no return allocation or stock reversal. The
    actual original blue relation and unique same-ledger order and adjustment
    control lines certify its amount; a booked but inconsistent source remains visible
    with an unknown amount. Draft red invoices are not financial adjustments.
    """
    from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE

    if order.account_id != account_id:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
            "field": "original_order", "field_label": "原订单所属账套",
        })
    order_kind = EntityType.PURCHASE_ORDER.value if purchase else EntityType.SALE_ORDER.value
    return_kind = EntityType.PURCHASE_RETURN.value if purchase else EntityType.SALE_RETURN.value
    direction = InvoiceDirection.IN if purchase else InvoiceDirection.OUT
    control = ACCOUNTS_PAYABLE if purchase else ACCOUNTS_RECEIVABLE
    partner_id = order.supplier_id if purchase else order.customer_id
    partner_type = EntityType.SUPPLIER.value if purchase else EntityType.CUSTOMER.value
    invoice = models.Invoice
    blue_ids = {identity for (identity,) in db.query(invoice.id).filter_by(
        account_id=account_id, related_order_type=order_kind, related_order_id=order.id,
        direction=direction, is_red_invoice=False)}
    query = db.query(invoice).filter(
        invoice.account_id == account_id, invoice.direction == direction,
        invoice.is_red_invoice.is_(True), invoice.change_type_l1 == InvoiceChangeType.ALLOWANCE,
        invoice.booked_date_l1.isnot(None),
        or_(invoice.related_original_invoice_id.in_(blue_ids),
            and_(invoice.related_order_type == order_kind, invoice.related_order_id == order.id)),
    )
    if as_of is not None:
        query = query.filter(invoice.booked_date_l1 <= as_of)
    reds = query.order_by(invoice.id).all()
    if not reds:
        return ()
    ledger = get_ledger(db, account_id)
    original_day = _as_date(order.purchase_date_l1 if purchase else order.sale_date_l1)
    original_amount = None
    if ledger is not None:
        original_amount = _posted_control_amount(db, ledger.id, source_type=order_kind,
            source_id=order.id, move_type=order_kind, day=original_day, control=control,
            partner_id=partner_id, partner_type=partner_type, debit=not purchase,
            amount=order.total_price_l1, as_of=as_of)
    results = []
    for red in reds:
        amount = None
        relation = (red.related_order_type, red.related_order_id)
        if (original_amount is not None and original_day <= red.booked_date_l1
                and red.related_original_invoice_id in blue_ids
                and relation in ((None, None), (order_kind, order.id))
                and red.amount_with_tax_l1 is not None and red.amount_with_tax_l1 < 0
                and red.items and all(row.quantity_l1 == 0 for row in red.items)):
            amount = _posted_control_amount(db, ledger.id, source_type=EntityType.INVOICE.value,
                source_id=red.id, move_type=return_kind, day=red.booked_date_l1, control=control,
                partner_id=partner_id, partner_type=partner_type, debit=purchase,
                amount=-red.amount_with_tax_l1, as_of=as_of)
        results.append(PostedOrderAllowance(red.id, red.invoice_no, red.booked_date_l1, amount))
    return tuple(results)


def prior_red_totals(db: Session, account_id: int, original_invoice_id: int,
                     original_item_id: int, exclude_invoice_id: Optional[int] = None) -> dict:
    query = db.query(models.InvoiceItem).join(
        models.Invoice, models.InvoiceItem.invoice_id == models.Invoice.id
    ).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_original_invoice_id == original_invoice_id,
        models.Invoice.is_red_invoice == True,
        models.InvoiceItem.original_invoice_item_id == original_item_id,
    )
    if exclude_invoice_id is not None:
        query = query.filter(models.Invoice.id != exclude_invoice_id)
    rows = query.all()
    return {
        "quantity": sum((abs(_d(row.quantity_l1)) for row in rows), Decimal("0")),
        "net": sum((abs(_d(row.total_price_l1)) for row in rows), Decimal("0")),
        "tax": sum((abs(_d(row.tax_amount_l1)) for row in rows), Decimal("0")),
        "gross": sum((abs(_d(row.amount_with_tax_l1)) for row in rows), Decimal("0")),
    }


def _invalid_red_summary_source():
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
        "details": "红字发票原件与本账原蓝票或原票行不一致，请先核对原始关联。"})


def item_red_summary(db: Session, item, *, invoice) -> dict:
    if item.invoice_id != invoice.id or invoice.is_red_invoice:
        _invalid_red_summary_source()
    linked = db.query(
        models.InvoiceItem, models.Invoice.account_id,
        models.Invoice.related_original_invoice_id, models.Invoice.is_red_invoice,
    ).join(
        models.Invoice, models.InvoiceItem.invoice_id == models.Invoice.id
    ).filter(
        models.InvoiceItem.original_invoice_item_id == item.id,
        models.Invoice.booked_date_l1.isnot(None),
    ).all()
    # A legacy dangling/cross-book relation must not influence this book's
    # remaining amounts. Reject rather than silently omit it and allow a second
    # adjustment against an uncertain original.
    if any(account != invoice.account_id or original != invoice.id or not is_red
           for _, account, original, is_red in linked):
        _invalid_red_summary_source()
    reds = [row for row, _, _, _ in linked]
    applied_qty = sum((abs(_d(row.quantity_l1)) for row in reds), Decimal("0"))
    applied_net = sum((abs(_d(row.total_price_l1)) for row in reds), Decimal("0"))
    applied_tax = sum((abs(_d(row.tax_amount_l1)) for row in reds), Decimal("0"))
    applied_gross = sum((abs(_d(row.amount_with_tax_l1)) for row in reds), Decimal("0"))
    # B 类（§2.9）：发票行税额/价税合计的 NULL 是「不知道」，缺值当 0 会静默改写剩余额
    if item.tax_amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "tax_amount_l1", "field_label": "发票行税额"},
        )
    if item.amount_with_tax_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "amount_with_tax_l1", "field_label": "发票行价税合计"},
        )
    return {
        "red_applied_quantity": applied_qty,
        "red_applied_without_tax": applied_net.quantize(Q2, rounding=ROUND_HALF_UP),
        "red_applied_tax": applied_tax.quantize(Q2, rounding=ROUND_HALF_UP),
        "red_applied_with_tax": applied_gross.quantize(Q2, rounding=ROUND_HALF_UP),
        "remaining_quantity": max(_d(item.quantity_l1) - applied_qty, Decimal("0")),
        "remaining_without_tax": max(
            abs(_d(item.total_price_l1)) - applied_net, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
        # B 类（§2.9）：发票行税额/价税合计的 NULL 是「不知道」，缺值当 0 会静默改写剩余额
        "remaining_tax": max(
            abs(_d(item.tax_amount_l1)) - applied_tax, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
        "remaining_with_tax": max(
            abs(_d(item.amount_with_tax_l1)) - applied_gross, Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
    }


def invoice_red_summary(db: Session, invoice) -> dict:
    """发票列表红冲汇总：只统计已入账红票；草稿单独计数。"""
    is_red = invoice.is_red_invoice
    if is_red:
        original_no = None
        original = None
        if invoice.related_original_invoice_id:
            original = db.query(models.Invoice).filter_by(
                id=invoice.related_original_invoice_id,
                account_id=invoice.account_id,
                is_red_invoice=False,
            ).first()
            if original is None:
                _invalid_red_summary_source()
            original_no = original.invoice_no
        # The row reference must agree with the same real blue invoice as
        # the header. A legacy red with no row links remains a whole-invoice
        # historical record; never infer missing line identities.
        line_ids = {row.original_invoice_item_id for row in invoice.items
                    if row.original_invoice_item_id is not None}
        if line_ids:
            if original is None:
                _invalid_red_summary_source()
            owned_ids = {row[0] for row in db.query(models.InvoiceItem.id).filter(
                models.InvoiceItem.id.in_(line_ids),
                models.InvoiceItem.invoice_id == original.id,
            ).all()}
            if owned_ids != line_ids:
                _invalid_red_summary_source()
        return {
            "red_status": "effective" if invoice.booked_date_l1 else "draft",
            "original_invoice_id": invoice.related_original_invoice_id,
            "original_invoice_no": original_no,
            "red_applied_without_tax": None,
            "red_applied_tax": None,
            "red_applied_with_tax": None,
            "remaining_without_tax": None,
            "remaining_tax": None,
            "remaining_with_tax": None,
            "red_pending_count": 0,
        }

    reds = db.query(models.Invoice).filter(
        models.Invoice.account_id == invoice.account_id,
        models.Invoice.related_original_invoice_id == invoice.id,
        models.Invoice.is_red_invoice == True,
    ).all()
    effective = [red for red in reds if red.booked_date_l1 is not None]
    pending_count = len(reds) - len(effective)
    applied_net = sum((abs(_d(red.amount_without_tax_l1)) for red in effective), Decimal("0"))
    applied_tax = sum((abs(_d(red.tax_amount_l1)) for red in effective), Decimal("0"))
    applied_gross = sum((abs(_d(red.amount_with_tax_l1)) for red in effective), Decimal("0"))
    original_net = abs(_d(invoice.amount_without_tax_l1))
    original_tax = abs(_d(invoice.tax_amount_l1))
    original_gross = abs(_d(invoice.amount_with_tax_l1))
    remaining_net = max(original_net - applied_net, Decimal("0"))
    remaining_tax = max(original_tax - applied_tax, Decimal("0"))
    remaining_gross = max(original_gross - applied_gross, Decimal("0"))
    if not effective:
        status = "none"
    elif (remaining_net <= MONEY_TOLERANCE and remaining_tax <= MONEY_TOLERANCE
          and remaining_gross <= MONEY_TOLERANCE):
        status = "full"
    else:
        status = "partial"
    return {
        "red_status": status,
        "original_invoice_id": None,
        "original_invoice_no": None,
        "red_applied_without_tax": applied_net.quantize(Q2, rounding=ROUND_HALF_UP),
        "red_applied_tax": applied_tax.quantize(Q2, rounding=ROUND_HALF_UP),
        "red_applied_with_tax": applied_gross.quantize(Q2, rounding=ROUND_HALF_UP),
        "remaining_without_tax": remaining_net.quantize(Q2, rounding=ROUND_HALF_UP),
        "remaining_tax": remaining_tax.quantize(Q2, rounding=ROUND_HALF_UP),
        "remaining_with_tax": remaining_gross.quantize(Q2, rounding=ROUND_HALF_UP),
        "red_pending_count": pending_count,
    }


def red_covers_original(db: Session, original_invoice, *, include_unbooked_id=None) -> bool:
    """累计红冲是否覆盖原票全部行；无行明细的旧票按整票累计口径判断。"""
    original_items = list(original_invoice.items)
    from sqlalchemy import or_
    booked=models.Invoice.booked_date_l1.isnot(None)
    if include_unbooked_id is not None:booked=or_(booked,models.Invoice.id==include_unbooked_id)
    reds = db.query(models.Invoice).filter(
        models.Invoice.account_id == original_invoice.account_id,
        models.Invoice.related_original_invoice_id == original_invoice.id,
        models.Invoice.is_red_invoice == True,
        booked,
    ).all()
    totals = {}
    item_count = 0
    for red in reds:
        for row in red.items:
            if row.original_invoice_item_id is None:
                continue
            item_count += 1
            current = totals.setdefault(row.original_invoice_item_id, {
                "quantity": Decimal("0"), "net": Decimal("0"),
                "tax": Decimal("0"), "gross": Decimal("0"),
            })
            current["quantity"] += abs(_d(row.quantity_l1))
            current["net"] += abs(_d(row.total_price_l1))
            current["tax"] += abs(_d(row.tax_amount_l1))
            current["gross"] += abs(_d(row.amount_with_tax_l1))
    if item_count == 0:
        red_gross = sum((abs(_d(red.amount_with_tax_l1)) for red in reds), Decimal("0"))
        red_tax = sum((abs(_d(red.tax_amount_l1)) for red in reds), Decimal("0"))
        red_net = sum((abs(_d(red.amount_without_tax_l1)) for red in reds), Decimal("0"))
        return (
            red_gross + MONEY_TOLERANCE >= abs(_d(original_invoice.amount_with_tax_l1))
            and red_tax + MONEY_TOLERANCE >= abs(_d(original_invoice.tax_amount_l1))
            and red_net + MONEY_TOLERANCE >= abs(_d(original_invoice.amount_without_tax_l1))
        )
    for item in original_items:
        current = totals.get(item.id, {})
        if _d(current.get("quantity")) < _d(item.quantity_l1):
            return False
        for key, original_value in (
            ("net", item.total_price_l1),
            ("tax", item.tax_amount_l1),
            ("gross", item.amount_with_tax_l1),
        ):
            if original_value is not None and (
                    _d(current.get(key)) + MONEY_TOLERANCE < abs(_d(original_value))):
                return False
    return True


def _original_period_pending_reason(db, account_id, original_date, change_type):
    """原业务期间已月结且按原票日期冲红的待核理由；三处评审共用同一判据，
    期间查询只在这一处调 is_period_closed。"""
    if is_period_closed(db, account_id, original_date) and change_type == "correction":
        return f"原业务期间 {period_label(original_date)} 已月结且变更类型不明确"
    return None


def _has_declared_vat(db: Session, account_id: int, value) -> bool:
    from models_finance import VATDeclaration
    if value is None:
        return False
    if isinstance(value, datetime):
        value = value.date()
    return db.query(VATDeclaration.id).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period_start <= value,
        VATDeclaration.period_end >= value,
    ).first() is not None


def _normalize_red_item(item: dict, index: int):
    net_raw = item.get("amount_without_tax")
    tax_raw = item.get("tax_amount")
    gross_raw = item.get("amount_with_tax")
    if net_raw is None or gross_raw is None:
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": (
                f"红字发票第 {index} 行必须填写票面不含税金额和含税金额"
            )},
        )
    if tax_raw is None:
        raise BusinessError(
            code=ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED,
            data={"line": index},
        )
    net = _q(net_raw)
    tax = _q(tax_raw)
    gross = _q(gross_raw)
    if net > 0 or tax > 0 or gross > 0:
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": f"红字发票第 {index} 行的不含税/税额/含税必须为负数或零"},
        )
    value = LineTax(net=net, tax=tax, gross=gross)
    if not value.is_balanced():
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": (
                f"红字发票第 {index} 行不含税 {net} + 税额 {tax} ≠ 含税 {gross}"
            )},
        )
    return value


def prepare_red_invoice(
    db: Session,
    *,
    account_id: int,
    original_invoice,
    items,
    header_net,
    header_tax,
    header_gross,
    change_type: Optional[str] = None,
    change_date=None,
    original_business_date=None,
    review_status: Optional[str] = None,
    review_reason: Optional[str] = None,
    exclude_invoice_id: Optional[int] = None,
) -> dict:
    """返回红票归一化结果；不能可靠入账的原因写入 review_status/reason。"""
    change_type = change_type or InvoiceChangeType.CORRECTION
    if change_type not in RED_INVOICE_CHANGE_TYPES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "红字发票 change_type 只能是 correction/return/allowance"},
        )
    order = related_order(db, account_id, original_invoice)
    original_items = list(original_invoice.items)
    order_items = list(order.items) if order else []
    reference_count = len(original_items) or len(order_items)
    header_net, header_tax, header_gross = _q(header_net), _q(header_tax), _q(header_gross)
    if header_net > 0 or header_tax > 0 or header_gross > 0:
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": "红字发票整票不含税/税额/含税必须为负数或零"},
        )
    if (header_net + header_tax).quantize(Q2, rounding=ROUND_HALF_UP) != header_gross:
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": "红字发票整票不含税 + 税额 ≠ 含税"},
        )

    original_date = (
        _as_date(original_business_date)
        or (_as_date(order.purchase_date_l1) if order and hasattr(order, "purchase_date_l1") else None)
        or (_as_date(order.sale_date_l1) if order and hasattr(order, "sale_date_l1") else None)
        or _as_date(original_invoice.issue_date_l1)
    )
    change_date = _as_date(change_date)
    if change_type in CHANGE_TYPES_NEEDING_CHANGE_DATE and change_date is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "实物退货/销售折让必须填写实际退货或折让日期"},
        )
    change_date = change_date or original_date

    pending_reasons = []
    if review_status == "pending" and review_reason:
        pending_reasons.append(review_reason)

    if original_invoice.related_order_type in RED_LINE_EXEMPT_ORDER_TYPES:
        if original_invoice.direction == "in" and original_invoice.certification_status_l3 == "certified":
            pending_reasons.append(CERTIFIED_INPUT_REVIEW_REASON)
        if _has_declared_vat(db, account_id, original_invoice.issue_date_l1):
            pending_reasons.append("原发票所属期间已有增值税申报，红冲前需核对申报状态")
        reason = _original_period_pending_reason(db, account_id, original_date, change_type)
        if reason:
            pending_reasons.append(reason)
        return {
            "change_type": change_type,
            "original_business_date": original_date,
            "change_date": change_date,
            "review_status": "pending" if pending_reasons else "confirmed",
            "review_reason": "；".join(pending_reasons),
            "normalized_lines": [],
        }

    if change_type in CHANGE_TYPES_NEEDING_CHANGE_DATE and not items:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "实物退货/销售折让红票必须提供逐行明细"},
        )

    if not items:
        if reference_count > 1:
            pending_reasons.append(
                "原蓝票/原订单有多行，红字票没有行明细，无法逐行关联原票行")
        if original_invoice.direction == "in" and original_invoice.certification_status_l3 == "certified":
            pending_reasons.append(CERTIFIED_INPUT_REVIEW_REASON)
        if _has_declared_vat(db, account_id, original_invoice.issue_date_l1):
            pending_reasons.append("原发票所属期间已有增值税申报，红冲前需核对申报状态")
        reason = _original_period_pending_reason(db, account_id, original_date, change_type)
        if reason:
            pending_reasons.append(reason)
        return {
            "change_type": change_type,
            "original_business_date": original_date,
            "change_date": change_date,
            "review_status": "pending" if pending_reasons else "confirmed",
            "review_reason": "；".join(pending_reasons),
            "normalized_lines": [],
        }

    normalized = []
    seen_original_ids = set()
    for index, item in enumerate(items, start=1):
        original_item_id = item.get("original_invoice_item_id")
        if not original_item_id:
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_LINE_LINK_REQUIRED,
                data={"line": index},
            )
        if original_item_id in seen_original_ids:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"红字发票第 {index} 行重复关联同一原票行"},
            )
        seen_original_ids.add(original_item_id)
        original_item = db.get(models.InvoiceItem, original_item_id)
        if original_item is None or original_item.invoice_id != original_invoice.id:
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_LINE_LINK_REQUIRED,
                data={"line": index},
            )
        if original_item.product_id != item.get("product_id"):
            raise BusinessError(
                code=ErrorCode.INVOICE_FACE_INVALID,
                data={"details": (
                    f"红字发票第 {index} 行商品 {item.get('product_id')} "
                    f"与原蓝票行商品 {original_item.product_id} 不一致"
                )},
            )
        value = _normalize_red_item(item, index)
        quantity = Decimal(str(item.get("quantity", 0)))
        if change_type == "allowance" and quantity != 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "销售折让不退货，红字行数量必须为 0"},
            )
        if change_type == "return" and quantity <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "实物退货红字行数量必须大于 0"},
            )

        original_tax = original_item.tax_amount_l1
        original_gross = original_item.amount_with_tax_l1
        if original_tax is None or original_gross is None:
            if len(original_items) == 1:
                original_tax = original_invoice.tax_amount_l1
                original_gross = original_invoice.amount_with_tax_l1
            else:
                raise BusinessError(
                    code=ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED,
                    data={"line": index},
                )
        prior = prior_red_totals(
            db, account_id, original_invoice.id, original_item.id,
            exclude_invoice_id=exclude_invoice_id,
        )
        if prior["quantity"] + quantity > _d(original_item.quantity_l1):
            raise BusinessError(
                code=ErrorCode.RED_INVOICE_EXCEEDS_ORIGINAL,
                data={"line": index, "detail": (
                    f"累计数量 {prior['quantity'] + quantity} > 原数量 {original_item.quantity_l1}"
                )},
            )
        for label, prior_amount, current_amount, original_amount in (
            ("不含税", prior["net"], abs(value.net), abs(_d(original_item.total_price_l1))),
            ("税额", prior["tax"], abs(value.tax), abs(_d(original_tax))),
            ("含税", prior["gross"], abs(value.gross), abs(_d(original_gross))),
        ):
            if prior_amount + current_amount > original_amount + MONEY_TOLERANCE:
                raise BusinessError(
                    code=ErrorCode.RED_INVOICE_EXCEEDS_ORIGINAL,
                    data={"line": index, "detail": (
                        f"累计{label} {prior_amount + current_amount} > 原行{label} {original_amount}"
                    )},
                )
        if (original_invoice.related_order_type == EntityType.PURCHASE_ORDER.value
                and change_type in (InvoiceChangeType.RETURN, InvoiceChangeType.CORRECTION)):
            orig_qty = _d(original_item.quantity_l1)
            cumulative_qty = prior["quantity"] + quantity
            expected_gross = (
                abs(_d(original_gross)) * cumulative_qty / orig_qty).quantize(Q2, rounding=ROUND_HALF_UP)
            expected_current_gross = (expected_gross - prior["gross"]).quantize(Q2, rounding=ROUND_HALF_UP)
            if (abs(value.gross) - expected_current_gross).copy_abs() > MONEY_TOLERANCE:
                pending_reasons.append(
                    f"红字发票第 {index} 行金额 {abs(value.gross)} 与原行累计含税 "
                    f"{expected_current_gross} 差异待核，不修改红票数字")
        normalized.append({
            "product_id": item.get("product_id"),
            "quantity": item.get("quantity"),
            "unit_price": item.get("unit_price"),
            "tax_rate": item.get("tax_rate"),
            "line_net": value.net,
            "line_tax": value.tax,
            "line_gross": value.gross,
            "original_invoice_item_id": original_item_id,
        })

    values = [LineTax(row["line_net"], row["line_tax"], row["line_gross"])
              for row in normalized]
    totals = summarize_lines(values)
    if totals != (header_net, header_tax, header_gross):
        raise BusinessError(
            code=ErrorCode.INVOICE_FACE_INVALID,
            data={"details": (
                f"红字行合计与整票不平：行不含税 {totals[0]}/{header_net}，"
                f"行税额 {totals[1]}/{header_tax}，行含税 {totals[2]}/{header_gross}"
            )},
        )

    if original_invoice.direction == "in" and original_invoice.certification_status_l3 == "certified":
        pending_reasons.append(CERTIFIED_INPUT_REVIEW_REASON)
    if _has_declared_vat(db, account_id, original_invoice.issue_date_l1):
        pending_reasons.append("原发票所属期间已有增值税申报，红冲前需核对申报状态")
    reason = _original_period_pending_reason(db, account_id, original_date, change_type)
    if reason:
        pending_reasons.append(reason)
    if change_type in CHANGE_TYPES_NEEDING_CHANGE_DATE and is_period_closed(
            db, account_id, change_date):
        pending_reasons.append(
            f"实际退货/折让期间 {period_label(change_date)} 已月结")
    if (original_invoice.related_order_type == EntityType.PURCHASE_ORDER.value
            and change_type == "allowance"):
        net_total = sum((abs(row["line_net"]) for row in normalized), Decimal("0"))
        if net_total > HALF_CENT_THRESHOLD:
            pending_reasons.append(
                f"采购折让含不含税净额 {net_total.quantize(Q2, rounding=ROUND_HALF_UP)}，"
                "需按原采购行、库存和出库记录分配，待处理、尚未入账")

    return {
        "change_type": change_type,
        "original_business_date": original_date,
        "change_date": change_date,
        "review_status": "pending" if pending_reasons else "confirmed",
        "review_reason": "；".join(pending_reasons),
        "normalized_lines": normalized,
    }


def _review_block(red, reason):
    return BusinessError(ErrorCode.RED_INVOICE_REVIEW_REQUIRED, data={
        "invoice_no": red.invoice_no, "reason": reason})


def _review_original(db, account_id, red):
    original = db.query(models.Invoice).filter_by(
        account_id=account_id, id=red.related_original_invoice_id,
        is_red_invoice=False).one_or_none()
    if (not red.is_red_invoice or red.account_id != account_id or original is None
            or red.direction != InvoiceDirection.IN or original.direction != InvoiceDirection.IN
            or original.certification_status_l3 != "certified" or original.invoice_type != "special"
            or red.invoice_type != original.invoice_type):
        raise _review_block(red, "仅实际同账已认证进项专票及它的已登记红票可作本税务复核")
    require_red_invoice_order_link(original, red.related_order_type, red.related_order_id)
    return original


def _review_fingerprint(original, red):
    """Bind the audit to immutable, exact ticket facts, not a client status flag."""
    def facts(invoice):
        fields = ("id", "account_id", "invoice_no", "invoice_code", "direction", "invoice_type",
                  "related_original_invoice_id", "related_order_type", "related_order_id",
                  "certification_status_l3", "certification_date_l3", "issue_date_l1",
                  "change_type_l1", "change_date_l1", "original_business_date_l1",
                  "amount_without_tax_l1", "tax_amount_l1", "amount_with_tax_l1")
        line_fields = ("id", "product_id", "original_invoice_item_id", "quantity_l1",
                       "unit_price_l1", "tax_rate_l1", "total_price_l1", "tax_amount_l1",
                       "amount_with_tax_l1")
        return {**{k: getattr(invoice, k) for k in fields},
                "lines": [{k: getattr(line, k) for k in line_fields}
                          for line in sorted(invoice.items, key=lambda line: line.id)]}
    payload = json.dumps({"original": facts(original), "red": facts(red)},
                         sort_keys=True, ensure_ascii=False, default=str)
    return sha256(payload.encode("utf-8")).hexdigest()


def require_certified_review_facts(db, account_id, red):
    """Read-only proof: only the sole certification review reason is removable.

    Use the same persisted line, source and allocation facts as posting. No
    supplied replacement rows, status flag, or asserted amount is authority.
    """
    from policy.business_date import as_business_date, require_business_date_reached
    from services.purchase_effective_basis import effective_purchase_basis
    from services.return_allocation import prepare_return
    from enums import OrderStatus
    original = _review_original(db, account_id, red)
    order = related_order(db, account_id, original)
    if (red.booked_date_l1 is not None or red.is_reversed or original.is_reversed
            or original.related_order_type != EntityType.PURCHASE_ORDER.value or order is None
            or order.status != OrderStatus.COMPLETED):
        raise _review_block(red, "未入账红票必须有真实已过账原采购及未冲尽原蓝票")
    if red.change_type_l1 not in (InvoiceChangeType.RETURN, InvoiceChangeType.CORRECTION):
        raise _review_block(red, "认证进项折让的实际累计税额尚待核，不能由人工状态复核解除")
    if not red.items or not original.items:
        raise _review_block(red, "必须保留真实逐行红票和原票行，不能仅以整票金额确认")
    if any(value is None for value in (original.issue_date_l1, original.certification_date_l3,
            red.issue_date_l1, order.purchase_date_l1, red.original_business_date_l1,
            red.change_date_l1, red.amount_without_tax_l1, red.tax_amount_l1, red.amount_with_tax_l1)):
        raise _review_block(red, "原票、认证、原业务、实际变更日期或票面金额缺证")
    day = as_business_date(red.issue_date_l1)
    order_day = as_business_date(order.purchase_date_l1)
    change_day = as_business_date(red.change_date_l1)
    require_business_date_reached(day)
    if (as_business_date(original.issue_date_l1) > day
            or as_business_date(original.certification_date_l3) > day
            or as_business_date(red.original_business_date_l1) != order_day
            or not order_day <= change_day <= day):
        raise _review_block(red, "原业务、实际红票、变更和认证日期不一致")
    if is_period_closed(db, account_id, day):
        raise BusinessError(ErrorCode.PERIOD_CLOSED, data={"period": period_label(day), "action": "复核红票"})
    if _has_declared_vat(db, account_id, original.certification_date_l3) or _has_declared_vat(db, account_id, day):
        raise _review_block(red, "实际认证或红票所属期已有增值税申报，须正式核对申报版本")
    original_rows = {line.id: line for line in original.items}
    rows = []
    for line in red.items:
        source = original_rows.get(line.original_invoice_item_id)
        if (source is None or source.product_id != line.product_id
                or any(getattr(row, field) is None for row in (source, line)
                       for field in ("quantity_l1", "unit_price_l1", "tax_rate_l1",
                                     "total_price_l1", "tax_amount_l1", "amount_with_tax_l1"))
                or source.quantity_l1 <= 0 or line.quantity_l1 < 0):
            raise _review_block(red, "实际原红票行、数量、价税字段必须完整且同商品")
        rows.append({"original_invoice_item_id": source.id, "product_id": line.product_id,
                     "quantity": line.quantity_l1, "unit_price": line.unit_price_l1,
                     "tax_rate": line.tax_rate_l1, "amount_without_tax": line.total_price_l1,
                     "tax_amount": line.tax_amount_l1, "amount_with_tax": line.amount_with_tax_l1})
    prepared = prepare_red_invoice(db, account_id=account_id, original_invoice=original,
        items=rows, header_net=red.amount_without_tax_l1, header_tax=red.tax_amount_l1,
        header_gross=red.amount_with_tax_l1, change_type=red.change_type_l1,
        change_date=red.change_date_l1, original_business_date=red.original_business_date_l1,
        exclude_invoice_id=red.id)
    if (prepared["review_reason"] != CERTIFIED_INPUT_REVIEW_REASON
            or prepared["review_status"] != "pending"):
        raise _review_block(red, prepared["review_reason"] or "尚有实际税务复核范围以外的待核事实")
    effective = effective_purchase_basis(db, account_id, order, as_of=day)
    if (not effective["vat"] or effective["tax_invoice"].id != original.id):
        raise _review_block(red, "实际有效进项税凭证与此原认证发票不一致")
    order_items = {item.product_id: item for item in order.items}
    for line in red.items:
        item = order_items.get(line.product_id)
        actual = effective["lines"].get(line.product_id)
        if item is None or actual is None:
            raise _review_block(red, "实际红票商品没有同账原采购价税来源")
        if line.quantity_l1 <= 0:
            raise _review_block(red, "必须有实际退货/更正正数量")
        allocation = prepare_return(db, account_id=account_id,
            order_type=EntityType.PURCHASE_ORDER.value, order_id=order.id,
            product_id=line.product_id, return_type=EntityType.INVOICE.value,
            return_date=day, quantity=line.quantity_l1, original_quantity=item.quantity_l1,
            original_cost=actual["cost"], original_tax=actual["tax"])
        if (allocation.current_cost != abs(line.total_price_l1)
                or allocation.current_tax != abs(line.tax_amount_l1)
                or allocation.current_cost + allocation.current_tax != abs(line.amount_with_tax_l1)):
            raise _review_block(red, "实际累计退货成本、进项税额和红票逐行价税不一致")
    return original


def certified_review_evidence(db, scope, red):
    """An approved status alone is never a tax review receipt."""
    original = _review_original(db, scope.account_id, red)
    fingerprint = _review_fingerprint(original, red)
    rows = db.query(models.OperationLog).filter_by(account_id=scope.account_id,
        entity_type=EntityType.INVOICE.value, entity_id=red.id, operation="update").all()
    proofs = [row.business_source for row in rows if isinstance(row.business_source, dict)
              and row.business_source.get("kind") == "certified_red_review"]
    if len(proofs) != 1:
        raise _review_block(red, "未找到唯一实际人工税务复核记录")
    proof = proofs[0]
    if (red.review_status_l1 != "confirmed" or not red.review_reason_l1
            or not proof.get("reviewer_user_id") or proof.get("ledger_uid") != scope.ledger_uid
            or proof.get("basis") != red.review_reason_l1
            or proof.get("original_invoice_id") != original.id or proof.get("red_invoice_id") != red.id
            or proof.get("fingerprint") != fingerprint):
        raise _review_block(red, "人工税务复核依据与当前原红票实际事实不一致")
    return proof


def prepare_certified_review(db, scope, red, reason):
    if scope.session_kind != "browser" or not scope.authenticated_user_id:
        raise _review_block(red, "必须由实际登录的用户在前台人工复核")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise _review_block(red, "必须填写非空实际核对认证及税务状态依据")
    if red.review_status_l1 != "pending":
        raise _review_block(red, "仅仍待核的实际原红票可以新作税务复核")
    if red.review_reason_l1 != CERTIFIED_INPUT_REVIEW_REASON:
        raise _review_block(red, "原红票仍有其他待核原因，必须按原业务核对，不能以税务复核解除")
    original = require_certified_review_facts(db, scope.account_id, red)
    return {"kind": "certified_red_review", "basis": reason.strip(),
            "original_invoice_id": original.id, "red_invoice_id": red.id,
            "ledger_uid": scope.ledger_uid, "reviewer_user_id": scope.authenticated_user_id,
            "fingerprint": _review_fingerprint(original, red)}
