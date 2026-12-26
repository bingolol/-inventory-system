"""漏冲只读检查（#463）：定位「已取消 / 已冲销，但原凭证仍生效」的差异。

追查链路：原单 → 明细行 → 有效收付款 → 资金流水 → 凭证。
- 已冲销的收款 / 付款：存在负数冲销记录（描述为「冲销收款 #<原id>」/「冲销付款 #<原id>」）；
- 已取消的销售单 / 采购单：status == cancelled；
- 原凭证仍生效：该来源存在 state=posted、is_reversal=False 的正向凭证，
  且账本里找不到 reversed_entry_id 指向它、state=posted 的反向凭证。

每条差异按根因聚合（一个原单 / 一笔原收付款只出一条）：多科目影响、多张流水都归在
同一条内，不把一笔金额重复计作多笔损失；总账多计与总账少计分开列、不互抵。
缺失的记录显式标「未找到」，金额为 None（不折 0），不生成链接。

只读：只做 SELECT，不写表、不改凭证与余额。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session

import account_codes
import models
import models_finance as mf
from enums import InvoiceDirection, OrderStatus, TransactionType
from errors import BusinessError, ErrorCode
from enums import RECONCILIATION_DIRECTION_LABELS, ReconciliationDirection
from operation_result import EntityType
from services.finance_reads import existing_ledger_id
from utils import Q2
from utils.price import MONEY_QUANT, quantum

_RECEIPT_REVERSAL_RE = re.compile(r"^冲销收款 #(\d+)$")
_PAYMENT_REVERSAL_RE = re.compile(r"^冲销付款 #(\d+)$")

ROOT_REVERSED_RECEIPT = "reversed_receipt_voucher_active"
ROOT_REVERSED_PAYMENT = "reversed_payment_voucher_active"
ROOT_CANCELLED_SALE_ORDER = "cancelled_sale_order_voucher_active"
ROOT_CANCELLED_PURCHASE_ORDER = "cancelled_purchase_order_voucher_active"

DIRECTION_OVERSTATED = ReconciliationDirection.OVERSTATED
DIRECTION_UNDERSTATED = ReconciliationDirection.UNDERSTATED

_DIRECTION_LABELS = {
    DIRECTION_OVERSTATED: "总账多计",
    DIRECTION_UNDERSTATED: "总账少计",
}
_EFFECT_LABELS = RECONCILIATION_DIRECTION_LABELS
_ROOT_CAUSE_LABELS = {
    ROOT_REVERSED_RECEIPT: "收款已冲销，原收款凭证仍生效",
    ROOT_REVERSED_PAYMENT: "付款已冲销，原付款凭证仍生效",
    ROOT_CANCELLED_SALE_ORDER: "销售单已取消，原销售凭证仍生效",
    ROOT_CANCELLED_PURCHASE_ORDER: "采购单已取消，原采购凭证仍生效",
}
_ORIGINAL_VOUCHER_LABELS = {
    ROOT_REVERSED_RECEIPT: "原收款凭证",
    ROOT_REVERSED_PAYMENT: "原付款凭证",
    ROOT_CANCELLED_SALE_ORDER: "原销售凭证",
    ROOT_CANCELLED_PURCHASE_ORDER: "原采购凭证",
}
_BASIS_LEAD = {
    ROOT_REVERSED_RECEIPT: "BR-6：冲销收款须用红字反向分录冲红原收款凭证（《会计基础工作规范》第五十一条）",
    ROOT_REVERSED_PAYMENT: "BR-6：冲销付款须用红字反向分录冲红原付款凭证（《会计基础工作规范》第五十一条）",
    ROOT_CANCELLED_SALE_ORDER: "BR-6：整单取消须冲红原销售凭证（《会计基础工作规范》第五十一条）",
    ROOT_CANCELLED_PURCHASE_ORDER: "BR-6：整单取消须冲红原采购凭证（《会计基础工作规范》第五十一条）",
}

_SCOPE = (
    "漏冲只读检查：已取消的销售/采购订单、已冲销的收款/付款，其原凭证是否已冲红"
    "（存在 reversed_entry_id 指向原凭证的已过账反向凭证）。只读，不修改任何业务数据。"
)
_OUT_OF_SCOPE = [
    {"key": "expense_reversal", "label": "费用冲红等其他来源",
     "reason": "本次范围只含已取消订单与已冲销收付款的原凭证"},
    {"key": "non_posted_vouchers", "label": "草稿/作废凭证",
     "reason": "只核对已过账（state=posted）凭证是否仍生效"},
]
_AI_INSTRUCTION_NOT_RUN = (
    "账本尚未建账（未建总账），漏冲只读检查未运行；不能读作已核清。"
)
_AI_INSTRUCTION_PASSED = (
    "本次漏冲检查范围内未发现差异（已取消订单与已冲销收付款的原凭证均已冲红）；"
    "本次只覆盖漏冲，未覆盖其他核对，不代表全部账务已核清。"
)
_HANDLING_NOTE = (
    "只读检查不修改任何数据，也不自动补记凭证；请核对原单与原凭证后按正式更正流程处理，"
    "保留原凭证与更正记录。"
)


def _money_text(value) -> str:
    return format(Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP), "f")


def _price_text(value) -> str:
    d = Decimal(str(value)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    text = format(d, "f")
    if "." not in text:
        return text + ".00"
    whole, frac = text.split(".")
    frac = frac.rstrip("0")
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"{whole}.{frac}"


def _rate_text(value) -> str:
    d = Decimal(str(value)).quantize(quantum(3), rounding=ROUND_HALF_UP)
    text = format(d, "f")
    if "." not in text:
        return text
    whole, frac = text.split(".")
    frac = frac.rstrip("0")
    return whole if not frac else f"{whole}.{frac}"


def _date_value(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _date_text(value) -> Optional[str]:
    day = _date_value(value)
    return day.isoformat() if day is not None else None


def _effect_direction(account_type: str, net: Decimal) -> str:
    """净影响（借-贷）让该科目余额/发生额变大还是变小。"""
    if account_type.startswith("asset") and account_type != "asset_contra":
        return DIRECTION_OVERSTATED if net > 0 else DIRECTION_UNDERSTATED
    if account_type == "expense":
        return DIRECTION_OVERSTATED if net > 0 else DIRECTION_UNDERSTATED
    # 负债、权益、收入、备抵资产：贷方为增加
    return DIRECTION_OVERSTATED if net < 0 else DIRECTION_UNDERSTATED


def _anchor_priority(account_code: str, account_type: str) -> int:
    if account_code in (account_codes.CASH_ON_HAND, account_codes.BANK_DEPOSITS):
        return 0
    if account_type.startswith("asset") and account_type != "asset_contra":
        return 1
    if account_type.startswith("liability") or account_type == "equity":
        return 2
    if account_type == "income":
        return 3
    return 4


def _account_effects(moves, accounts_by_id) -> list:
    """把仍生效的原凭证按科目汇总净影响（借-贷），锚定科目排第一。"""
    totals: dict[int, Decimal] = {}
    for move in moves:
        for line in move.line_ids:
            net = Decimal(str(line.debit_l2)) - Decimal(str(line.credit_l2))
            if line.ledger_account_id in totals:
                totals[line.ledger_account_id] = totals[line.ledger_account_id] + net
            else:
                totals[line.ledger_account_id] = net
    rows = []
    for account_id, net in totals.items():
        if net == 0:
            continue
        account = accounts_by_id.get(account_id)
        if account is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "AccountMoveLine.ledger_account_id",
                      "details": f"凭证分录引用的科目 #{account_id} 不在当前账本科目表，无法判定漏冲方向"},
            )
        direction = _effect_direction(account.account_type, net)
        rows.append({
            "account_id": account.id,
            "account_code": account.code,
            "account_name": account.name,
            "account_type": account.account_type,
            "net": _money_text(net),
            "direction": direction,
            "direction_label": _EFFECT_LABELS[direction],
            "amount": _money_text(abs(net)),
            "_net": net,
            "_priority": _anchor_priority(account.code, account.account_type),
        })
    rows.sort(key=lambda row: (row["_priority"], -abs(row["_net"]), row["account_code"]))
    return rows


def _voucher_view(move, role_label: str, accounts_by_id) -> dict:
    lines = []
    for line in sorted(move.line_ids, key=lambda row: row.id):
        account = accounts_by_id.get(line.ledger_account_id)
        if account is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "AccountMoveLine.ledger_account_id",
                      "details": f"凭证 #{move.id} 的分录引用了账本科目表外的科目 #{line.ledger_account_id}"},
            )
        lines.append({
            "account_code": account.code,
            "account_name": account.name,
            "debit": _money_text(line.debit_l2),
            "credit": _money_text(line.credit_l2),
            "name": line.name,
        })
    return {
        "role": "original",
        "role_label": role_label,
        "found": True,
        "status_label": "已找到（仍生效）",
        "id": move.id,
        "name": move.name,
        "move_type": move.move_type,
        "date": _date_text(move.date_l1),
        "state": move.state,
        "amount": _money_text(move.amount_total_l2),
        "lines": lines,
        "route": f"/finance/books?tab=journal&move_id={move.id}",
        "route_label": f"会计账簿 → 凭证查询 → 凭证 #{move.id}",
    }


def _missing_voucher_view() -> dict:
    """应有反向凭证未找到：金额/编号/链接一律 None，不补零、不发假链接。"""
    return {
        "role": "reversal_entry",
        "role_label": "应有反向凭证",
        "found": False,
        "status_label": "未找到",
        "id": None,
        "name": None,
        "move_type": None,
        "date": None,
        "state": None,
        "amount": None,
        "lines": [],
        "route": None,
        "route_label": None,
    }


def _transaction_view(tx, role: str, role_label: str) -> dict:
    if tx is None:
        return {
            "role": role,
            "role_label": role_label,
            "found": False,
            "status_label": "未找到",
            "id": None,
            "bank_account_id": None,
            "transaction_type": None,
            "transaction_type_label": None,
            "amount": None,
            "signed_amount": None,
            "date": None,
            "description": None,
            "tx_source_type": None,
            "tx_source_id": None,
        }
    is_inflow = tx.transaction_type == TransactionType.INFLOW
    amount = Decimal(str(tx.amount_l1))
    return {
        "role": role,
        "role_label": role_label,
        "found": True,
        "status_label": "已找到",
        "id": tx.id,
        "bank_account_id": tx.bank_account_id,
        "transaction_type": tx.transaction_type,
        "transaction_type_label": "流入" if is_inflow else "流出",
        "amount": _money_text(amount),
        "signed_amount": _money_text(amount if is_inflow else -amount),
        "date": _date_text(tx.transaction_date_l1),
        "description": tx.description,
        "tx_source_type": tx.source_type,
        "tx_source_id": tx.source_id,
    }


def _cash_record_view(record, kind: str, reversal, original_tx, reversal_tx) -> dict:
    if kind == EntityType.RECEIPT.value:
        kind_label = "收款"
        date_value = record.receipt_date_l1
        method = record.receipt_method
        route = "/funds/transactions"
        route_label = "资金流水 → 收款记录"
    else:
        kind_label = "付款"
        date_value = record.payment_date_l1
        method = record.payment_method
        route = "/funds/transactions?tab=payment"
        route_label = "资金流水 → 付款记录"
    transactions = []
    if record.bank_account_id is not None:
        transactions.append(_transaction_view(original_tx, "original", f"原{kind_label}流水"))
    view = {
        "kind": kind,
        "kind_label": kind_label,
        "id": record.id,
        "found": True,
        "status": "reversed" if reversal is not None else "active",
        "status_label": "已冲销" if reversal is not None else "生效中",
        "amount": _money_text(record.amount_l1),
        "date": _date_text(date_value),
        "method": method,
        "bank_account_id": record.bank_account_id,
        "description": record.description,
        "settled_entity_type": record.settled_entity_type,
        "settled_entity_id": record.settled_entity_id,
        "route": route,
        "route_label": route_label,
        "reversal": None,
        "transactions": transactions,
    }
    if reversal is not None:
        view["reversal"] = {
            "id": reversal.id,
            "found": True,
            "amount": _money_text(reversal.amount_l1),
            "date": _date_text(reversal.receipt_date_l1 if kind == EntityType.RECEIPT.value
                               else reversal.payment_date_l1),
            "description": reversal.description,
            "bank_account_id": reversal.bank_account_id,
            "bank_transaction_id": reversal.bank_transaction_id,
        }
        if record.bank_account_id is not None:
            view["transactions"].append(
                _transaction_view(reversal_tx, "reversal_entry", f"冲销{kind_label}流水"))
    return view


def _sale_lines(db, account_id: int, order_id: int) -> list:
    rows = db.query(models.SaleItem).filter(
        models.SaleItem.order_id == order_id,
    ).order_by(models.SaleItem.id).all()
    lines = []
    for item in rows:
        product = db.query(models.Product).filter(
            models.Product.id == item.product_id,
            models.Product.account_id == account_id,
        ).first()
        lines.append({
            "id": item.id,
            "product_id": item.product_id,
            "product_name": product.name if product is not None else None,
            "quantity": item.quantity_l1,
            "unit_price": _price_text(item.unit_price_l1),
            "amount": _money_text(item.total_price_l1),
            "tax_rate": _rate_text(item.tax_rate_l1),
            "gross_unit_price": (
                _price_text(item.gross_unit_price_l1)
                if item.gross_unit_price_l1 is not None else None
            ),
        })
    return lines


def _purchase_lines(db, account_id: int, order_id: int) -> list:
    rows = db.query(models.PurchaseItem).filter(
        models.PurchaseItem.order_id == order_id,
    ).order_by(models.PurchaseItem.id).all()
    lines = []
    for item in rows:
        product = db.query(models.Product).filter(
            models.Product.id == item.product_id,
            models.Product.account_id == account_id,
        ).first()
        lines.append({
            "id": item.id,
            "product_id": item.product_id,
            "product_name": product.name if product is not None else None,
            "quantity": item.quantity_l1,
            "unit_price": _price_text(item.unit_price_l1),
            "amount": _money_text(item.total_price_l1),
            "tax_rate": _rate_text(item.tax_rate_l1),
            "tax_amount": (
                _money_text(item.tax_amount_l1) if item.tax_amount_l1 is not None else None
            ),
            "amount_with_tax": (
                _money_text(item.amount_with_tax_l1)
                if item.amount_with_tax_l1 is not None else None
            ),
        })
    return lines


def _order_document_view(db, order, kind: str) -> dict:
    if kind == EntityType.SALE_ORDER.value:
        return {
            "kind": kind,
            "kind_label": "销售单",
            "id": order.id,
            "no": order.order_no,
            "date": _date_text(order.sale_date_l1),
            "status": order.status,
            "status_label": "已取消" if order.status == OrderStatus.CANCELLED else order.status,
            "found": True,
            "lines": _sale_lines(db, order.account_id, order.id),
            "route": "/sales-customers",
            "route_label": "销售开单 → 销售记录",
        }
    return {
        "kind": kind,
        "kind_label": "采购单",
        "id": order.id,
        "no": order.order_no,
        "date": _date_text(order.purchase_date_l1),
        "status": order.status,
        "status_label": "已取消" if order.status == OrderStatus.CANCELLED else order.status,
        "found": True,
        "lines": _purchase_lines(db, order.account_id, order.id),
        "route": f"/supply-chain?tab=purchases&order={order.id}",
        "route_label": f"采购入库 → 采购记录 → 采购单 #{order.id}",
    }


def _cash_self_document_view(record, kind: str) -> dict:
    """没有可定位的原订单时，原单以收付款记录本身列出（不伪造订单号）。"""
    if kind == EntityType.RECEIPT.value:
        kind_label, date_value = "收款单", record.receipt_date_l1
        route, route_label = "/funds/transactions", "资金流水 → 收款记录"
    else:
        kind_label, date_value = "付款单", record.payment_date_l1
        route, route_label = "/funds/transactions?tab=payment", "资金流水 → 付款记录"
    return {
        "kind": kind,
        "kind_label": kind_label,
        "id": record.id,
        "no": None,
        "date": _date_text(date_value),
        "status": "reversed",
        "status_label": "已冲销",
        "found": True,
        "lines": [],
        "route": route,
        "route_label": route_label,
    }


def _resolve_order_for_receipt(db, account_id: int, receipt):
    """收款 → 原销售单（直挂订单，或经挂票的 related_order_type=sale_order）。"""
    if receipt.settled_entity_type == EntityType.SALE_ORDER.value and receipt.settled_entity_id:
        return db.query(models.SaleOrder).filter(
            models.SaleOrder.id == receipt.settled_entity_id,
            models.SaleOrder.account_id == account_id,
        ).first()
    if receipt.settled_entity_type == EntityType.INVOICE.value and receipt.settled_entity_id:
        invoice = db.query(models.Invoice).filter(
            models.Invoice.id == receipt.settled_entity_id,
            models.Invoice.account_id == account_id,
        ).first()
        if (invoice is not None
                and invoice.related_order_type == EntityType.SALE_ORDER.value
                and invoice.related_order_id):
            return db.query(models.SaleOrder).filter(
                models.SaleOrder.id == invoice.related_order_id,
                models.SaleOrder.account_id == account_id,
            ).first()
    return None


def _resolve_order_for_payment(db, account_id: int, payment):
    if payment.settled_entity_type == EntityType.PURCHASE_ORDER.value and payment.settled_entity_id:
        return db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == payment.settled_entity_id,
            models.PurchaseOrder.account_id == account_id,
        ).first()
    return None


def _receipts_for_sale(db, account_id: int, sale_id: int) -> list:
    direct = db.query(models.Receipt).filter(
        models.Receipt.account_id == account_id,
        models.Receipt.amount_l1 > 0,
        models.Receipt.settled_entity_type == EntityType.SALE_ORDER.value,
        models.Receipt.settled_entity_id == sale_id,
    ).all()
    invoice_ids = [
        row[0] for row in db.query(models.Invoice.id).filter(
            models.Invoice.account_id == account_id,
            models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
            models.Invoice.related_order_id == sale_id,
            models.Invoice.direction == InvoiceDirection.OUT,
        ).all()
    ]
    via_invoice = []
    if invoice_ids:
        via_invoice = db.query(models.Receipt).filter(
            models.Receipt.account_id == account_id,
            models.Receipt.amount_l1 > 0,
            models.Receipt.settled_entity_type == EntityType.INVOICE.value,
            models.Receipt.settled_entity_id.in_(invoice_ids),
        ).all()
    by_id = {}
    for row in list(direct) + list(via_invoice):
        by_id[row.id] = row
    return [by_id[key] for key in sorted(by_id)]


def _payments_for_purchase(db, account_id: int, purchase_id: int) -> list:
    rows = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
        models.Payment.amount_l1 > 0,
        models.Payment.settled_entity_type == EntityType.PURCHASE_ORDER.value,
        models.Payment.settled_entity_id == purchase_id,
    ).order_by(models.Payment.id).all()
    return list(rows)


def _build_item(
    *,
    root_cause: str,
    root_ref: str,
    ledger_view: dict,
    source_document: dict,
    cash_records: list,
    active_moves: list,
    accounts_by_id,
    earliest_dates: list,
    notes: list,
) -> Optional[dict]:
    account_effects = _account_effects(active_moves, accounts_by_id)
    if not account_effects:
        return None
    anchor = account_effects[0]
    actual = anchor["_net"]
    direction = anchor["direction"]
    actual_text = _money_text(actual)
    difference_text = _money_text(actual)
    direction_label = _DIRECTION_LABELS[direction]
    effect_text = "，".join(
        f"{row['account_name']}（{row['account_code']}）{row['direction_label']} {row['amount']}"
        for row in account_effects
    )
    direction_summary = f"{direction_label} {_money_text(abs(actual))}：{effect_text}"

    related_vouchers = []
    voucher_role_label = _ORIGINAL_VOUCHER_LABELS[root_cause]
    for move in active_moves:
        related_vouchers.append(_voucher_view(move, voucher_role_label, accounts_by_id))
        related_vouchers.append(_missing_voucher_view())

    related_transactions = []
    for cash in cash_records:
        related_transactions.extend(cash["transactions"])

    dates = [day for day in earliest_dates if day is not None]
    earliest_date = min(dates).isoformat() if dates else None

    basis = (
        f"{_BASIS_LEAD[root_cause]}；原凭证与应有反向凭证相抵后，"
        f"{anchor['account_name']}（{anchor['account_code']}）净影响应为 0.00，"
        f"实际仍为 {actual_text}（{direction_label} {_money_text(abs(actual))}）。"
    )

    entries = []
    for move in active_moves:
        entries.append({
            "label": f"凭证查询：{voucher_role_label} #{move.id}（{move.name}）",
            "route": f"/finance/books?tab=journal&move_id={move.id}",
        })
    if source_document.get("found") and source_document.get("route"):
        source_no = source_document.get("no") or f"#{source_document['id']}"
        entries.append({
            "label": f"{source_document['route_label']}：{source_document['kind_label']} {source_no}",
            "route": source_document["route"],
        })
    for cash in cash_records:
        entries.append({
            "label": f"{cash['route_label']}：{cash['kind_label']} #{cash['id']}（{cash['status_label']}）",
            "route": cash["route"],
        })
    entries.append({
        "label": "助手查询凭证分录（list_journal_entries）",
        "mcp_tool": "list_journal_entries",
    })

    public_effects = [
        {key: value for key, value in row.items() if not key.startswith("_")}
        for row in account_effects
    ]
    public_cash_records = [
        {key: value for key, value in cash.items() if key != "transactions"}
        for cash in cash_records
    ]

    return {
        "key": f"{root_cause}:{root_ref}",
        "root_cause": root_cause,
        "root_cause_label": _ROOT_CAUSE_LABELS[root_cause],
        "ledger": dict(ledger_view),
        "earliest_date": earliest_date,
        "source_document": source_document,
        "cash_records": public_cash_records,
        "related_transactions": related_transactions,
        "related_vouchers": related_vouchers,
        "expected_value": "0.00",
        "actual_value": actual_text,
        "difference_amount": difference_text,
        "difference_direction": direction,
        "difference_direction_label": direction_label,
        "direction_summary": direction_summary,
        "anchor_account": {
            "account_code": anchor["account_code"],
            "account_name": anchor["account_name"],
        },
        "account_effects": public_effects,
        "basis": basis,
        "handling_entry": {"note": _HANDLING_NOTE, "entries": entries},
        "notes": list(notes),
        "_abs_difference": abs(actual),
    }


def _empty_summary() -> dict:
    return {
        "total": 0,
        "by_direction": {
            DIRECTION_OVERSTATED: {
                "direction": DIRECTION_OVERSTATED,
                "direction_label": _DIRECTION_LABELS[DIRECTION_OVERSTATED],
                "count": 0, "amount": None,
            },
            DIRECTION_UNDERSTATED: {
                "direction": DIRECTION_UNDERSTATED,
                "direction_label": _DIRECTION_LABELS[DIRECTION_UNDERSTATED],
                "count": 0, "amount": None,
            },
        },
        "by_root_cause": {},
    }


def _summarize(items: list) -> dict:
    summary = _empty_summary()
    summary["total"] = len(items)
    buckets = {
        DIRECTION_OVERSTATED: Decimal("0"),
        DIRECTION_UNDERSTATED: Decimal("0"),
    }
    counts = {
        DIRECTION_OVERSTATED: 0,
        DIRECTION_UNDERSTATED: 0,
    }
    by_root = {}
    for item in items:
        direction = item["difference_direction"]
        counts[direction] = counts[direction] + 1
        buckets[direction] = buckets[direction] + item["_abs_difference"]
        root = item["root_cause"]
        by_root[root] = by_root.get(root, 0) + 1
    for direction in (DIRECTION_OVERSTATED, DIRECTION_UNDERSTATED):
        bucket = summary["by_direction"][direction]
        bucket["count"] = counts[direction]
        bucket["amount"] = _money_text(buckets[direction]) if counts[direction] else None
    summary["by_root_cause"] = by_root
    return summary


def _public_item(item: dict) -> dict:
    return {key: value for key, value in item.items() if not key.startswith("_")}


def _parse_original_id(description: Optional[str], pattern) -> Optional[int]:
    if not description:
        return None
    matched = pattern.match(description.strip())
    return int(matched.group(1)) if matched else None


def _bank_tx_by_id(db, account_id: int, tx_id: Optional[int]):
    if not tx_id:
        return None
    return db.query(models.BankTransaction).filter(
        models.BankTransaction.id == tx_id,
        models.BankTransaction.account_id == account_id,
    ).first()


def _reversal_for_record(record, mirrors_by_original: dict):
    mirrors = mirrors_by_original.get(record.id)
    if not mirrors:
        return None
    return sorted(mirrors, key=lambda row: row.id)[0]


def _cash_views_for_record(db, account_id: int, record, kind: str, mirrors_by_original: dict):
    reversal = _reversal_for_record(record, mirrors_by_original)
    original_tx = _bank_tx_by_id(db, account_id, record.bank_transaction_id)
    reversal_tx = (
        _bank_tx_by_id(db, account_id, reversal.bank_transaction_id)
        if reversal is not None else None
    )
    view = _cash_record_view(record, kind, reversal, original_tx, reversal_tx)
    dates = []
    for tx in (original_tx, reversal_tx):
        if tx is not None:
            dates.append(_date_value(tx.transaction_date_l1))
    notes = []
    if record.bank_account_id is None:
        notes.append(f"该{view['kind_label']}无银行账户（现金/往来），不涉及银行流水。")
    elif original_tx is None:
        notes.append(f"原{view['kind_label']}流水未找到（收款/付款记录的 bank_transaction_id 无对应流水）。")
    if record.bank_account_id is not None and reversal is not None and reversal_tx is None:
        notes.append(f"冲销{view['kind_label']}流水未找到（冲销记录的 bank_transaction_id 无对应流水）。")
    return view, dates, notes


def missed_reversal_check(db: Session, account_id: int) -> dict:
    """漏冲只读检查入口（GET /api/accounting/missed-reversals 与月结共用）。"""
    ledger_id = existing_ledger_id(db, account_id)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    ledger_view = {
        "account_id": account_id,
        "account_name": account.name if account is not None else None,
        "ledger_id": ledger_id,
    }
    if ledger_id is None:
        return {
            "check": "missed_reversal",
            "check_label": "漏冲只读检查",
            "read_only": True,
            "status": "not_run",
            "ledger": ledger_view,
            "scope": _SCOPE,
            "summary": _empty_summary(),
            "items": [],
            "coverage": {
                "scanned": [],
                "skipped": [{
                    "key": "vouchers", "label": "凭证比对",
                    "reason": "未建总账，没有已过账凭证可核对",
                }],
                "out_of_scope": list(_OUT_OF_SCOPE),
                "note": "未建总账：本检查未运行，不能读作已核清。",
            },
            "ai_instruction": _AI_INSTRUCTION_NOT_RUN,
        }

    accounts = db.query(mf.LedgerAccount).filter(
        mf.LedgerAccount.ledger_id == ledger_id,
    ).all()
    accounts_by_id = {row.id: row for row in accounts}

    moves = db.query(mf.AccountMove).filter(
        mf.AccountMove.ledger_id == ledger_id,
        mf.AccountMove.state == "posted",
    ).order_by(mf.AccountMove.id).all()

    reversed_move_ids = set()
    originals_by_source: dict[tuple, list] = defaultdict(list)
    for move in moves:
        if move.is_reversal:
            if move.reversed_entry_id is not None:
                reversed_move_ids.add(move.reversed_entry_id)
        else:
            originals_by_source[(move.source_type, move.source_id)].append(move)

    receipts = db.query(models.Receipt).filter(
        models.Receipt.account_id == account_id,
    ).order_by(models.Receipt.id).all()
    receipts_by_id = {row.id: row for row in receipts}
    receipt_mirrors: dict[int, list] = defaultdict(list)
    for row in receipts:
        if Decimal(str(row.amount_l1)) < 0:
            original_id = _parse_original_id(row.description, _RECEIPT_REVERSAL_RE)
            if original_id is not None:
                receipt_mirrors[original_id].append(row)

    payments = db.query(models.Payment).filter(
        models.Payment.account_id == account_id,
    ).order_by(models.Payment.id).all()
    payments_by_id = {row.id: row for row in payments}
    payment_mirrors: dict[int, list] = defaultdict(list)
    for row in payments:
        if Decimal(str(row.amount_l1)) < 0:
            original_id = _parse_original_id(row.description, _PAYMENT_REVERSAL_RE)
            if original_id is not None:
                payment_mirrors[original_id].append(row)

    cancelled_sales = db.query(models.SaleOrder).filter(
        models.SaleOrder.account_id == account_id,
        models.SaleOrder.status == OrderStatus.CANCELLED,
    ).order_by(models.SaleOrder.id).all()
    cancelled_purchases = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.account_id == account_id,
        models.PurchaseOrder.status == OrderStatus.CANCELLED,
    ).order_by(models.PurchaseOrder.id).all()

    skipped = []
    items = []

    def _add_item(item):
        if item is not None:
            items.append(item)
        return item

    # 1) 已冲销收款 → 原收款凭证仍生效
    for original_id in sorted(receipt_mirrors):
        original = receipts_by_id.get(original_id)
        if original is None or Decimal(str(original.amount_l1)) <= 0:
            skipped.append({
                "key": "reversed_receipt_missing_original",
                "label": f"冲销收款 #{sorted(receipt_mirrors[original_id], key=lambda r: r.id)[0].id}",
                "reason": f"原收款 #{original_id} 未找到，无法定位原收款凭证",
            })
            continue
        active_moves = [
            move for move in originals_by_source.get((EntityType.RECEIPT.value, original.id), [])
            if move.id not in reversed_move_ids
        ]
        if not active_moves:
            continue
        order = _resolve_order_for_receipt(db, account_id, original)
        if order is not None:
            source_document = _order_document_view(db, order, EntityType.SALE_ORDER.value)
            notes = []
        else:
            source_document = _cash_self_document_view(original, EntityType.RECEIPT.value)
            notes = ["未找到关联的销售单，原单以收款记录本身列出。"]
        cash_view, tx_dates, cash_notes = _cash_views_for_record(
            db, account_id, original, EntityType.RECEIPT.value, receipt_mirrors)
        dates = [
            _date_value(original.receipt_date_l1),
            _date_value(cash_view["reversal"]["date"]) if cash_view["reversal"] else None,
        ] + [_date_value(move.date_l1) for move in active_moves] + tx_dates
        _add_item(_build_item(
            root_cause=ROOT_REVERSED_RECEIPT,
            root_ref=f"{EntityType.RECEIPT.value}:{original.id}",
            ledger_view=ledger_view,
            source_document=source_document,
            cash_records=[cash_view],
            active_moves=active_moves,
            accounts_by_id=accounts_by_id,
            earliest_dates=dates,
            notes=notes + cash_notes,
        ))

    # 2) 已冲销付款 → 原付款凭证仍生效
    for original_id in sorted(payment_mirrors):
        original = payments_by_id.get(original_id)
        if original is None or Decimal(str(original.amount_l1)) <= 0:
            skipped.append({
                "key": "reversed_payment_missing_original",
                "label": f"冲销付款 #{sorted(payment_mirrors[original_id], key=lambda r: r.id)[0].id}",
                "reason": f"原付款 #{original_id} 未找到，无法定位原付款凭证",
            })
            continue
        active_moves = [
            move for move in originals_by_source.get((EntityType.PAYMENT.value, original.id), [])
            if move.id not in reversed_move_ids
        ]
        if not active_moves:
            continue
        order = _resolve_order_for_payment(db, account_id, original)
        if order is not None:
            source_document = _order_document_view(db, order, EntityType.PURCHASE_ORDER.value)
            notes = []
        else:
            source_document = _cash_self_document_view(original, EntityType.PAYMENT.value)
            notes = ["未找到关联的采购单，原单以付款记录本身列出。"]
        cash_view, tx_dates, cash_notes = _cash_views_for_record(
            db, account_id, original, EntityType.PAYMENT.value, payment_mirrors)
        dates = [
            _date_value(original.payment_date_l1),
            _date_value(cash_view["reversal"]["date"]) if cash_view["reversal"] else None,
        ] + [_date_value(move.date_l1) for move in active_moves] + tx_dates
        _add_item(_build_item(
            root_cause=ROOT_REVERSED_PAYMENT,
            root_ref=f"{EntityType.PAYMENT.value}:{original.id}",
            ledger_view=ledger_view,
            source_document=source_document,
            cash_records=[cash_view],
            active_moves=active_moves,
            accounts_by_id=accounts_by_id,
            earliest_dates=dates,
            notes=notes + cash_notes,
        ))

    # 3) 已取消销售单 → 原销售凭证仍生效
    for order in cancelled_sales:
        active_moves = [
            move for move in originals_by_source.get((EntityType.SALE_ORDER.value, order.id), [])
            if move.id not in reversed_move_ids
        ]
        if not active_moves:
            continue
        cash_records = []
        dates = [_date_value(order.sale_date_l1)]
        notes = []
        for receipt in _receipts_for_sale(db, account_id, order.id):
            cash_view, tx_dates, cash_notes = _cash_views_for_record(
                db, account_id, receipt, EntityType.RECEIPT.value, receipt_mirrors)
            cash_records.append(cash_view)
            dates.append(_date_value(receipt.receipt_date_l1))
            dates.extend(tx_dates)
            notes.extend(cash_notes)
        dates.extend(_date_value(move.date_l1) for move in active_moves)
        _add_item(_build_item(
            root_cause=ROOT_CANCELLED_SALE_ORDER,
            root_ref=f"{EntityType.SALE_ORDER.value}:{order.id}",
            ledger_view=ledger_view,
            source_document=_order_document_view(db, order, EntityType.SALE_ORDER.value),
            cash_records=cash_records,
            active_moves=active_moves,
            accounts_by_id=accounts_by_id,
            earliest_dates=dates,
            notes=notes,
        ))

    # 4) 已取消采购单 → 原采购凭证仍生效
    for order in cancelled_purchases:
        active_moves = [
            move for move in originals_by_source.get((EntityType.PURCHASE_ORDER.value, order.id), [])
            if move.id not in reversed_move_ids
        ]
        if not active_moves:
            continue
        cash_records = []
        dates = [_date_value(order.purchase_date_l1)]
        notes = []
        for payment in _payments_for_purchase(db, account_id, order.id):
            cash_view, tx_dates, cash_notes = _cash_views_for_record(
                db, account_id, payment, EntityType.PAYMENT.value, payment_mirrors)
            cash_records.append(cash_view)
            dates.append(_date_value(payment.payment_date_l1))
            dates.extend(tx_dates)
            notes.extend(cash_notes)
        dates.extend(_date_value(move.date_l1) for move in active_moves)
        _add_item(_build_item(
            root_cause=ROOT_CANCELLED_PURCHASE_ORDER,
            root_ref=f"{EntityType.PURCHASE_ORDER.value}:{order.id}",
            ledger_view=ledger_view,
            source_document=_order_document_view(db, order, EntityType.PURCHASE_ORDER.value),
            cash_records=cash_records,
            active_moves=active_moves,
            accounts_by_id=accounts_by_id,
            earliest_dates=dates,
            notes=notes,
        ))

    summary = _summarize(items)
    if items:
        status = "differences_found"
        ai_instruction = (
            f"发现 {summary['total']} 条漏冲差异（总账多计 {summary['by_direction'][DIRECTION_OVERSTATED]['count']} 条、"
            f"总账少计 {summary['by_direction'][DIRECTION_UNDERSTATED]['count']} 条）。"
            "请逐条查看 items 的原单及行、关联流水与凭证、应有值、实际值、差额方向、依据与处理入口；"
            "只读检查不自动更正，按正式更正流程处理。"
        )
    elif skipped:
        status = "needs_review"
        reasons = "；".join(entry["reason"] for entry in skipped)
        ai_instruction = (
            f"本次漏冲检查有 {len(skipped)} 项待核（{reasons}），不能读作已核清；"
            "请补齐缺失记录后再核对。"
        )
    else:
        status = "passed"
        ai_instruction = _AI_INSTRUCTION_PASSED

    return {
        "check": "missed_reversal",
        "check_label": "漏冲只读检查",
        "read_only": True,
        "status": status,
        "ledger": ledger_view,
        "scope": _SCOPE,
        "summary": summary,
        "items": [_public_item(item) for item in items],
        "coverage": {
            "scanned": [
                {"key": "reversed_receipts", "label": "已冲销收款", "count": len(receipt_mirrors)},
                {"key": "reversed_payments", "label": "已冲销付款", "count": len(payment_mirrors)},
                {"key": "cancelled_sale_orders", "label": "已取消销售单", "count": len(cancelled_sales)},
                {"key": "cancelled_purchase_orders", "label": "已取消采购单", "count": len(cancelled_purchases)},
                {"key": "posted_moves", "label": "总账已过账凭证", "count": len(moves)},
            ],
            "skipped": skipped,
            "out_of_scope": list(_OUT_OF_SCOPE),
            "note": "覆盖范围：已取消的销售/采购订单与已冲销的收款/付款的原凭证冲红情况；其他来源未核。",
        },
        "ai_instruction": ai_instruction,
    }
