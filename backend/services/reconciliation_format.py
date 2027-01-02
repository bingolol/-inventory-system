"""独立核对的金额/单据视图与明细项构造（从 independent_reconciliation 拆出）。"""
from __future__ import annotations
from utils.date_text import iso_date as _iso_date

from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional

from enums import (
    OrderStatus,
    ReconciliationDirection,
    ReconciliationItemStatus,
    RECONCILIATION_DIRECTION_LABELS,
    RelatedDocumentKind,
)
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.reconciliation_types import (
    ReconciliationItem, STATUS_DIFFERENCES, STATUS_NEEDS_REVIEW, STATUS_PASSED,
)
from utils import Q2, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

ITEM_DIFFERENCE = ReconciliationItemStatus.DIFFERENCE
ITEM_PENDING = ReconciliationItemStatus.PENDING_REVIEW

DIRECTION_OVERSTATED = ReconciliationDirection.OVERSTATED
DIRECTION_UNDERSTATED = ReconciliationDirection.UNDERSTATED
DIRECTION_LABELS = RECONCILIATION_DIRECTION_LABELS

ORDER_STATUS_LABELS = {
    OrderStatus.PENDING: "待处理",
    OrderStatus.COMPLETED: "已完成",
    OrderStatus.CANCELLED: "已取消",
    OrderStatus.SUSPENDED: "已挂起",
}

_ZERO = Decimal("0")
_QTY_QUANT = Decimal("1")

def _parse_money(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _qty(value) -> Decimal:
    return to_decimal(value).quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)


def _format_money(value) -> Optional[str]:
    if value is None:
        return None
    return str(_parse_money(value))


def _fmt_qty(value) -> Optional[str]:
    if value is None:
        return None
    q = _qty(value)
    if q == q.to_integral_value():
        return str(int(q))
    return str(q)




def _as_datetime(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return value


def _signed_move_value(move) -> Decimal:
    """库存流水带方向价值：数量非零时方向由数量符号表达，纯价值调整（数量为 0）按带符号成本。"""
    quantity = to_decimal(move.quantity_l1)
    cost = to_decimal(move.total_cost_l2)
    if quantity > 0:
        return cost
    if quantity < 0:
        return -cost
    return cost


def _move_abs_cost(move) -> Decimal:
    return abs(to_decimal(move.total_cost_l2))


def _direction(expected: Decimal, actual: Decimal, *, higher_is_overstated: bool) -> str:
    delta = actual - expected
    overstated = delta > 0 if higher_is_overstated else delta < 0
    return DIRECTION_OVERSTATED if overstated else DIRECTION_UNDERSTATED


def _ledger_view(account) -> dict:
    return {
        "account_id": account.id,
        "account_name": account.name,
        "account_code": account.code,
    }


def _handling(label: str, entries: list) -> dict:
    return {
        "label": label,
        "note": "只读核对不自动更正；请从原单入口核实后按正式业务接口处理。",
        "entries": entries,
    }


def _object_key(
    section: str,
    category: str,
    source_kind,
    source_id,
    key_suffix: str = "",
) -> str:
    """核对对象的稳定查找键：分项、分类、来源种类、来源标识与明细后缀。"""
    return ":".join(
        part for part in (
            section,
            category,
            str(source_kind),
            str(source_id),
            key_suffix,
        ) if part
    )


def _make_item(
    *,
    section: str,
    category: str,
    category_label: str,
    root_cause: str,
    root_cause_label: str,
    ledger: dict,
    earliest_date: Optional[str],
    source_document: dict,
    related_transactions: list,
    related_vouchers: list,
    expected_value: Optional[str],
    actual_value: Optional[str],
    difference_amount: Optional[str],
    direction: Optional[str],
    basis: str,
    handling_entry: dict,
    key_suffix: str = "",
    status: str,
    missing_actual: bool = False,
    notes: Optional[list] = None,
    actual_display: Optional[str] = None,
    evidence_identity: str,
) -> ReconciliationItem:
    if status not in (ITEM_DIFFERENCE, ITEM_PENDING):
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "独立核对明细必须有明确的已证实差异或待核状态"})
    if actual_display is None:
        actual_display = actual_value if actual_value is not None else "未找到"
    key = _object_key(
        section, category,
        source_document.get("kind"), source_document.get("id"), key_suffix,
    )
    return {
        "key": key,
        "key_suffix": key_suffix or "",
        "section": section,
        "category": category,
        "category_label": category_label,
        "root_cause": root_cause,
        "root_cause_label": root_cause_label,
        "status": status,
        "is_difference": status == ITEM_DIFFERENCE,
        "ledger": ledger,
        "earliest_date": earliest_date,
        "source_document": source_document,
        "related_transactions": related_transactions,
        "related_vouchers": related_vouchers,
        "expected_value": expected_value,
        "actual_value": actual_value,
        "actual_display": actual_display,
        "missing_actual": missing_actual,
        "difference_amount": difference_amount,
        "difference_direction": direction,
        "difference_direction_label": DIRECTION_LABELS.get(direction) if direction else None,
        "basis": basis,
        "handling_entry": handling_entry,
        "notes": list(notes or []),
        "evidence_identity": evidence_identity,
    }


def _independent_item(*, status: str, **kwargs) -> ReconciliationItem:
    """本模块产出的明细项是跨源独立证据（独立核对）；其他证据身份必须显式声明。"""
    return _make_item(evidence_identity="independent", status=status, **kwargs)


def _difference_item(
    *,
    kind: str,
    expected: Decimal,
    actual: Optional[Decimal],
    higher_is_overstated: bool,
    **kwargs,
) -> Optional[ReconciliationItem]:
    """按容差生成差异项：相等返回 None；actual=None 表示应有记录未找到，不补零。"""
    fmt = _format_money if kind == "money" else _fmt_qty
    tol = MONEY_TOLERANCE if kind == "money" else _ZERO
    if actual is None:
        if expected == 0:
            return None
        return _make_item(
            status=ITEM_DIFFERENCE,
            expected_value=fmt(expected),
            actual_value=None,
            actual_display="未找到",
            missing_actual=True,
            difference_amount=None,
            direction=DIRECTION_UNDERSTATED,
            evidence_identity="independent",
            **kwargs,
        )
    if abs(actual - expected) <= tol:
        return None
    delta = actual - expected
    return _make_item(
        status=ITEM_DIFFERENCE,
        expected_value=fmt(expected),
        actual_value=fmt(actual),
        difference_amount=fmt(abs(delta)),
        direction=_direction(expected, actual, higher_is_overstated=higher_is_overstated),
        evidence_identity="independent",
        **kwargs,
    )


# ── 来源单据视图 ──────────────────────────────────────────────


def _product_doc(product) -> dict:
    return {
        "kind": EntityType.PRODUCT.value,
        "kind_label": "商品",
        "id": product.id,
        "no": product.sku or product.name,
        "found": True,
        "name": product.name,
        "date": None,
        "status": None,
        "status_label": None,
        "route": "/inventory-goods?tab=inventory",
        "route_label": f"商品 {product.name}",
        "lines": [],
    }


def _order_doc(order, *, kind: str, kind_label: str, date_value, lines: list, route: str) -> dict:
    status = order.status
    return {
        "kind": kind,
        "kind_label": kind_label,
        "id": order.id,
        "no": order.order_no,
        "found": True,
        "date": _iso_date(date_value),
        "status": status,
        "status_label": ORDER_STATUS_LABELS.get(status, status),
        "route": route,
        "route_label": f"{kind_label} {order.order_no}",
        "lines": lines,
    }


def _return_doc(doc, *, kind: str, kind_label: str, date_value, lines: list, route: str) -> dict:
    return {
        "kind": kind,
        "kind_label": kind_label,
        "id": doc.id,
        "no": doc.return_no,
        "found": True,
        "date": _iso_date(date_value),
        "status": doc.status,
        "status_label": doc.status,
        "route": route,
        "route_label": f"{kind_label} {doc.return_no}",
        "lines": lines,
    }


def _receipt_doc(receipt) -> dict:
    return {
        "kind": EntityType.RECEIPT.value,
        "kind_label": "收款记录",
        "id": receipt.id,
        "no": f"收款 #{receipt.id}",
        "found": True,
        "date": _iso_date(receipt.receipt_date_l1),
        "status": None,
        "status_label": None,
        "route": "/funds/transactions",
        "route_label": f"收款 #{receipt.id}",
        "lines": [],
    }


def _payment_doc(payment) -> dict:
    return {
        "kind": EntityType.PAYMENT.value,
        "kind_label": "付款记录",
        "id": payment.id,
        "no": f"付款 #{payment.id}",
        "found": True,
        "date": _iso_date(payment.payment_date_l1),
        "status": None,
        "status_label": None,
        "route": "/funds/transactions",
        "route_label": f"付款 #{payment.id}",
        "lines": [],
    }


def _opening_doc(opening) -> dict:
    return {
        "kind": EntityType.OPENING_BALANCE.value,
        "kind_label": "期初余额",
        "id": opening.id,
        "no": f"期初 {_iso_date(opening.date_l1)}",
        "found": True,
        "date": _iso_date(opening.date_l1),
        "status": None,
        "status_label": None,
        "route": "/financial-reports",
        "route_label": f"期初余额 {_iso_date(opening.date_l1)}",
        "lines": [],
    }


def _bank_account_doc(bank_account) -> dict:
    return {
        "kind": RelatedDocumentKind.BANK_ACCOUNT,
        "kind_label": "银行账户",
        "id": bank_account.id,
        "no": bank_account.bank_name,
        "found": True,
        "date": None,
        "status": None,
        "status_label": None,
        "route": "/bank-accounts",
        "route_label": f"银行账户 {bank_account.bank_name}",
        "lines": [],
    }


def _ledger_doc(ledger_id: int, account) -> dict:
    return {
        "kind": RelatedDocumentKind.LEDGER,
        "kind_label": "总账",
        "id": ledger_id,
        "no": account.name,
        "found": True,
        "date": None,
        "status": None,
        "status_label": None,
        "route": "/finance/books",
        "route_label": "总账凭证",
        "lines": [],
    }


def _voucher_view(move, lines: list, account_codes: dict) -> dict:
    debit = sum((to_decimal(line.debit_l2) for line in lines), _ZERO)
    credit = sum((to_decimal(line.credit_l2) for line in lines), _ZERO)
    return {
        "kind": (EntityType.INVOICE.value if move.source_type == EntityType.INVOICE.value
                 else RelatedDocumentKind.VOUCHER),
        "id": move.id,
        "name": move.name,
        "date": _iso_date(move.date_l1),
        "state": move.state,
        "is_reversal": bool(move.is_reversal),
        "source_type": move.source_type,
        "source_id": move.source_id,
        "debit_total": _format_money(debit),
        "credit_total": _format_money(credit),
        "account_codes": sorted({
            account_codes.get(line.ledger_account_id, "")
            for line in lines if account_codes.get(line.ledger_account_id)
        }),
    }


def _section_status(items: list) -> str:
    if any(item["status"] == ITEM_DIFFERENCE for item in items):
        return STATUS_DIFFERENCES
    if any(item["status"] == ITEM_PENDING for item in items):
        return STATUS_NEEDS_REVIEW
    return STATUS_PASSED


def _item_summary(items: list) -> dict:
    differences = sum(1 for item in items if item["status"] == ITEM_DIFFERENCE)
    pending = sum(1 for item in items if item["status"] == ITEM_PENDING)
    return {
        "total": len(items),
        "differences": differences,
        "pending": pending,
    }


ADVANCER_PARTNER_TYPE = "advancer"

PARTNER_TYPE_LABELS = {
    ADVANCER_PARTNER_TYPE: "垫付人",
    EntityType.SUPPLIER.value: "供应商",
    EntityType.CUSTOMER.value: "客户",
}


def _order_lines_view(items, products) -> list:
    lines = []
    for item in items:
        product = products.get(item.product_id)
        lines.append({
            "product_id": item.product_id,
            "product_name": product.name if product else None,
            "quantity": _fmt_qty(item.quantity_l1),
            "unit_price": _format_money(item.unit_price_l1),
            "total_price": _format_money(item.total_price_l1),
        })
    return lines

def _partner_label(partner_type: Optional[str], partner_id) -> str:
    if not partner_type:
        return "未挂往来对象"
    label = PARTNER_TYPE_LABELS.get(partner_type, partner_type)
    if partner_id:
        return f"{label} #{partner_id}"
    return label
