"""红字发票行级校验：逐行金额、原蓝票行关联、累计红冲上限、待核状态。"""
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session

import models
from domain.line_tax import LineTax, summarize_lines
from errors import BusinessError, ErrorCode
from services.accounting_periods import is_period_closed, period_label
from utils import Q2
from utils.price import HALF_CENT_THRESHOLD, MONEY_TOLERANCE
from operation_result import EntityType
from enums import (CHANGE_TYPES_NEEDING_CHANGE_DATE, InvoiceChangeType, RED_INVOICE_CHANGE_TYPES)


RED_LINE_EXEMPT_ORDER_TYPES = (EntityType.FIXED_ASSET.value, EntityType.EXPENSE.value)


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    return value if isinstance(value, Decimal) else Decimal(str(value))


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


def item_red_summary(db: Session, item) -> dict:
    reds = db.query(models.InvoiceItem).join(
        models.Invoice, models.InvoiceItem.invoice_id == models.Invoice.id
    ).filter(
        models.InvoiceItem.original_invoice_item_id == item.id,
        models.Invoice.booked_date_l1.isnot(None),
    ).all()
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
        if invoice.related_original_invoice_id:
            original = db.get(models.Invoice, invoice.related_original_invoice_id)
            original_no = original.invoice_no if original else None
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
            pending_reasons.append("原进项发票已认证/抵扣，红冲前需核对税务状态")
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
            pending_reasons.append("原进项发票已认证/抵扣，红冲前需核对税务状态")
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
        pending_reasons.append("原进项发票已认证/抵扣，红冲前需核对税务状态")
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
