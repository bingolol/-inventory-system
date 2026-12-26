"""更正流程（只读）：更正清单、更正前后影响预览、更正后复核。

边界：
- 清单与预览、复核全部只读，不写任何业务数据、不派发写命令（writes 恒为 []）；
- 真实更正经用户确认后走正式业务接口（按原单类型登记，见 FORMAL 接口映射），
  保留原凭证和更正记录；本模块不提供直接改写数据的入口；
- 已结账月份不直接回写：入账日期落在已月结期间时预览阻断，正式接口命令层
  按原凭证日期同样受月结闸门拦截；系统不自动改日期、不自动添加平账分录；
- 更正后复核受影响的后续月份：按回放重新核对，列出清除情况与剩余差异。

单一真相源：差异与余额一律取自 services.history_replay.replay_history；
是否已月结只取 services.accounting_periods.is_period_closed；收付款是否已冲销
只取 services.reversal_status。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from account_codes import ACCOUNTS_RECEIVABLE, BANK_DEPOSITS, CASH_ON_HAND
from enums import RelatedDocumentKind
from errors import BusinessError, ErrorCode
from models import BankTransaction, CashFlowTransaction, Payment, Receipt
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.accounting_periods import get_ledger, is_period_closed, period_label
from services.history_replay import replay_history
from services.reconciliation_manifest import (
    CATEGORY_SPECS,
    REVERSAL_RECHECK_CATEGORIES,
    is_object_evidence_category,
)
from services.reconciliation_types import Blocker
from services.reversal_status import payment_is_reversed, receipt_is_reversed
from source_ref import SourceRef
from utils import Q2, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

CHECK_CORRECTION_LIST = "correction_list"
CHECK_CORRECTION_PREVIEW = "correction_preview"
CHECK_CORRECTION_RECHECK = "correction_recheck"

DATE_RULE_ORIGINAL = "original_document"
DATE_RULE_USER = "user_selected"
DATE_RULE_LABELS = {
    DATE_RULE_ORIGINAL: "按原单日期入账",
    DATE_RULE_USER: "由用户明确选择日期",
}
DATE_SOURCE_LABELS = {
    DATE_RULE_ORIGINAL: "原单日期",
    DATE_RULE_USER: "用户指定日期",
}

ANOMALY_STATUS_ABSENT = "absent"
ANOMALY_STATUS_UNREVIEWED = "unreviewed"
ANOMALY_STATUS_LABELS = {
    "active": "仍存在",
    "corrected": "已更正",
    ANOMALY_STATUS_ABSENT: "未再出现",
    ANOMALY_STATUS_UNREVIEWED: "未复核",
}

RECHECK_CLEARED = "cleared"
RECHECK_CLEARED_WITH_REMAINING = "cleared_with_remaining"
RECHECK_STILL_ACTIVE = "still_active"
RECHECK_UNREVIEWED = "unreviewed"
RECHECK_STATUS_LABELS = {
    RECHECK_CLEARED: "已清除",
    RECHECK_CLEARED_WITH_REMAINING: "已清除但仍有其他差异",
    RECHECK_STILL_ACTIVE: "差异仍存在",
    RECHECK_UNREVIEWED: "未复核",
}

MISSING_STATUS = "未找到"
TRACE_ROUTES = {
    RelatedDocumentKind.STOCK_MOVE: ("/inventory-goods?tab=inventory", "库存流水"),
    RelatedDocumentKind.BANK_TRANSACTION: ("/bank-accounts", "银行流水"),
    RelatedDocumentKind.CASH_FLOW_TRANSACTION: ("/cash-flows", "现金流水"),
    EntityType.RECEIPT.value: ("/funds/transactions", "收款记录"),
    EntityType.PAYMENT.value: ("/funds/transactions", "付款记录"),
}
_LINE_DOC_KINDS = frozenset({
    EntityType.SALE_ORDER.value,
    EntityType.PURCHASE_ORDER.value,
    EntityType.SALE_RETURN.value,
    EntityType.PURCHASE_RETURN.value,
})
_AGGREGATE_DOC_KINDS = frozenset({
    RelatedDocumentKind.LEDGER,
    RelatedDocumentKind.BANK_ACCOUNT,
    EntityType.CUSTOMER.value,
    EntityType.SUPPLIER.value,
})
_INTERFACE_BASE = {
    "requires_confirmation": True,
    "preserves_original": True,
    "audit_logged": True,
}
INTERFACE_NOTE = (
    "真实更正经用户确认后走该正式业务接口：保留原凭证和更正记录并写入审计日志；"
    "已结账月份不直接回写，不自动改日期、不自动添加平账分录。"
)
SCOPE_NOTE = (
    "清单只读：不修改任何业务数据，不自动更正；请从原单入口核实后按正式业务接口处理。"
)
PREVIEW_NOTE = (
    "预览只读：不模拟写入，不自动改日期、不自动添加平账分录；"
    "更正后请用更正后复核接口复核受影响的后续月份。"
)
RECHECK_NOTE = (
    "复核只读：重新回放核对受影响的后续月份；更早月份不回改，不把后续更正倒算到此前月份。"
)
AI_INSTRUCTION = (
    "更正清单与更正前后影响预览只读，不代表已更正。真实更正经用户确认后走正式业务接口，"
    "保留原凭证和更正记录；已结账月份不直接回写，不自动改日期、不自动添加平账分录；"
    "更正后复核受影响的后续月份，以复核结果为准。"
)


# ── 月份工具 ──────────────────────────────────────────────────────────────


def _month_start(month_key: str) -> date:
    try:
        year, month = (int(part) for part in month_key.split("-"))
        return date(year, month, 1)
    except (AttributeError, TypeError, ValueError):
        raise BusinessError(
            code=ErrorCode.CORRECTION_REQUEST_INVALID,
            data={"details": f"月份格式错误: {month_key}，应为 YYYY-MM"},
        )


def _month_range_keys(start_month: str, end_month: str) -> list[str]:
    start = _month_start(start_month)
    end = _month_start(end_month)
    if start > end:
        raise BusinessError(
            code=ErrorCode.CORRECTION_REQUEST_INVALID,
            data={"details": "开始月份不能晚于结束月份"},
        )
    keys: list[str] = []
    cursor = start
    while cursor <= end:
        keys.append(cursor.strftime("%Y-%m"))
        if cursor.month == 12:
            cursor = date(cursor.year + 1, 1, 1)
        else:
            cursor = date(cursor.year, cursor.month + 1, 1)
    return keys


def _iso_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


# ── 追溯视图：原单、行、流水与凭证 ────────────────────────────────────────


def _missing_entry(kind: str, label: str, note: str) -> dict:
    return {"kind": kind, "label": label, "status": MISSING_STATUS, "note": note}


def _normalize_source_document(raw: Optional[dict]) -> dict:
    if not raw:
        return {
            "kind": None,
            "kind_label": "原单",
            "id": None,
            "no": None,
            "found": False,
            "date": None,
            "status": None,
            "status_label": None,
            "route": None,
            "route_label": MISSING_STATUS,
            "lines": [],
        }
    doc = dict(raw)
    if doc.get("found") is not True or doc.get("id") is None:
        doc["found"] = False
        doc["route"] = None
        doc["route_label"] = MISSING_STATUS
    return doc


def _normalize_lines(doc: dict) -> dict:
    lines = list(doc.get("lines") or [])
    if lines:
        items = []
        for index, line in enumerate(lines, start=1):
            row = dict(line)
            row["line_no"] = index
            items.append(row)
        return {"items": items, "status": "found"}
    if doc.get("kind") in _LINE_DOC_KINDS:
        return {"items": [], "status": "missing"}
    return {"items": [], "status": "not_applicable"}


def _normalize_transaction(entry: dict) -> dict:
    row = dict(entry)
    kind = row.get("kind")
    route_pair = TRACE_ROUTES.get(kind)
    row["found"] = row.get("found") is not False and row.get("id") is not None
    if row["found"] and route_pair is not None:
        row["route"] = route_pair[0]
        row["route_label"] = f"{route_pair[1]} #{row.get('id')}"
    else:
        row["route"] = None
        row["route_label"] = None if row["found"] else MISSING_STATUS
    return row


def _normalize_voucher(entry: dict) -> dict:
    row = dict(entry)
    found = row.get("id") is not None
    row["found"] = found
    if found:
        row["route"] = f"/finance/books?tab=journal&move_id={row['id']}"
        name = row.get("name")
        row["route_label"] = f"凭证 #{row['id']}（{name}）" if name else f"凭证 #{row['id']}"
    else:
        row["route"] = None
        row["route_label"] = MISSING_STATUS
    return row


def _missing_actual_kind(anomaly: dict) -> str:
    text = f"{anomaly.get('category') or ''} {anomaly.get('root_cause') or ''}".lower()
    if "voucher" in text:
        return "voucher"
    if "flow" in text or "bank" in text or "cash" in text:
        return "transaction"
    return "actual_record"


def _normalize_trace(anomaly: dict) -> dict:
    first = anomaly.get("first_anomaly") or {}
    doc = _normalize_source_document(anomaly.get("source_document"))
    lines = _normalize_lines(doc)
    transactions = [_normalize_transaction(row) for row in first.get("related_transactions") or []]
    vouchers = [_normalize_voucher(row) for row in first.get("related_vouchers") or []]
    missing_actual = first.get("missing_actual") is True

    missing: list[dict] = []
    if doc.get("found") is not True:
        missing.append(_missing_entry(
            "source_document", "原单", "原单未找到，不补零、不发假链接"))
    if lines["status"] == "missing":
        missing.append(_missing_entry(
            "lines", "原单明细行", "原单明细行未找到，不发假链接"))

    if vouchers:
        vouchers_block = {"items": vouchers, "status": "found"}
    elif missing_actual and _missing_actual_kind(anomaly) == "voucher":
        vouchers_block = {"items": [], "status": "missing"}
        missing.append(_missing_entry(
            "voucher", "应有凭证", "差异项应有凭证未找到，不补零、不发假链接"))
    else:
        vouchers_block = {"items": [], "status": "not_recorded"}

    if transactions:
        transactions_block = {"items": transactions, "status": "found"}
    elif missing_actual and _missing_actual_kind(anomaly) == "transaction":
        transactions_block = {"items": [], "status": "missing"}
        missing.append(_missing_entry(
            "transaction", "应有流水", "差异项应有流水未找到，不补零、不发假链接"))
    else:
        transactions_block = {"items": [], "status": "not_recorded"}

    if missing_actual and _missing_actual_kind(anomaly) == "actual_record":
        missing.append(_missing_entry(
            "actual_record", "应有记录", "差异项应有记录未找到，不补零、不发假链接"))

    return {
        "source_document": doc,
        "lines": lines,
        "transactions": transactions_block,
        "vouchers": vouchers_block,
        "missing": missing,
        "complete": not missing and doc.get("found") is True,
    }


# ── 正式业务接口映射 ──────────────────────────────────────────────────────


def _interface(kind: str, *, label: str, method: str, path: str,
               resolved_path: str, target: dict, date_rule: str,
               note: str = INTERFACE_NOTE) -> dict:
    return {
        "kind": kind,
        "available": True,
        "label": label,
        "method": method,
        "path": path,
        "resolved_path": resolved_path,
        "target": target,
        "date_rule": date_rule,
        "date_rule_label": DATE_RULE_LABELS[date_rule],
        "note": note,
        "reason": None,
        **_INTERFACE_BASE,
    }


def _unavailable(reason: str, *, kind: str = "unavailable") -> dict:
    return {
        "kind": kind,
        "available": False,
        "label": "正式业务接口未登记",
        "method": None,
        "path": None,
        "resolved_path": None,
        "target": None,
        "date_rule": None,
        "date_rule_label": None,
        "note": "不自动更正、不自动添加平账分录；请从原单入口核实后按对应正式流程处理。",
        "reason": reason,
        **_INTERFACE_BASE,
    }


def _voucher_reversal_interfaces(voucher_targets: list[dict]) -> list[dict]:
    interfaces = []
    for target in voucher_targets:
        move_id = target["move_id"]
        name = target.get("name")
        label = f"凭证 #{move_id}（{name}）" if name else f"凭证 #{move_id}"
        interfaces.append(_interface(
            "voucher_reversal",
            label="凭证冲红（补冲原凭证）",
            method="POST",
            path="/api/finance/journal/moves/{move_id}/reverse",
            resolved_path=f"/api/finance/journal/moves/{move_id}/reverse",
            target={"kind": RelatedDocumentKind.VOUCHER, "id": move_id, "label": label},
            date_rule=DATE_RULE_ORIGINAL,
            note=(
                "原单已冲销但原凭证仍生效：走通用凭证冲红正式接口，保留原凭证并生成"
                "冲红凭证与审计记录；已结账月份不直接回写，不自动改日期、不自动添加平账分录。"
            ),
        ))
    return interfaces


def _formal_interfaces_for(
    anomaly: dict,
    *,
    already_reversed: bool = False,
    voucher_targets: Optional[list[dict]] = None,
    bank_tx_is_mirror: bool = False,
) -> list[dict]:
    """按原单类型登记正式业务接口；每条都要求确认、保留原凭证、写审计。"""
    doc = _normalize_source_document(anomaly.get("source_document"))
    if doc.get("found") is not True:
        return [_unavailable("原单未找到，无法定位正式业务接口；请从账本流水与凭证核实。")]

    kind = doc.get("kind")
    doc_id = doc.get("id")
    label = doc.get("kind_label") or kind
    target = {"kind": kind, "id": doc_id, "label": doc.get("no") or f"{label} #{doc_id}"}
    root_cause = anomaly.get("root_cause")

    if kind in (EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        noun = "收款" if kind == EntityType.RECEIPT.value else "付款"
        if already_reversed:
            if voucher_targets:
                return _voucher_reversal_interfaces(voucher_targets)
            return [_unavailable(
                f"原{noun}已冲销但未定位到仍生效的原凭证，请从凭证入口核对后处理。")]
        if kind == EntityType.RECEIPT.value:
            return [_interface(
                "receipt_reverse", label=f"红冲{noun}", method="POST",
                path="/api/receipts/{receipt_id}/reverse",
                resolved_path=f"/api/receipts/{doc_id}/reverse",
                target=target, date_rule=DATE_RULE_ORIGINAL,
            )]
        return [_interface(
            "payment_reverse", label=f"红冲{noun}", method="POST",
            path="/api/payments/{payment_id}/reverse",
            resolved_path=f"/api/payments/{doc_id}/reverse",
            target=target, date_rule=DATE_RULE_ORIGINAL,
        )]

    if kind == EntityType.EXPENSE.value:
        return [_interface(
            "expense_reverse", label="红冲费用", method="POST",
            path="/api/expenses/{expense_id}/reverse",
            resolved_path=f"/api/expenses/{doc_id}/reverse",
            target=target, date_rule=DATE_RULE_ORIGINAL,
        )]
    if kind == EntityType.INVOICE.value:
        return [_interface(
            "invoice_reverse", label="红冲发票", method="POST",
            path="/api/invoices/{invoice_id}/reverse",
            resolved_path=f"/api/invoices/{doc_id}/reverse",
            target=target, date_rule=DATE_RULE_ORIGINAL,
        )]
    if kind in (EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value):
        prefix = "sales" if kind == EntityType.SALE_ORDER.value else "purchases"
        noun = "销售单" if kind == EntityType.SALE_ORDER.value else "采购单"
        param = "sale_id" if kind == EntityType.SALE_ORDER.value else "purchase_id"
        return [
            _interface(
                f"{prefix}_cancel", label=f"取消{noun}", method="POST",
                path=f"/api/{prefix}/{{{param}}}/cancel",
                resolved_path=f"/api/{prefix}/{doc_id}/cancel",
                target=target, date_rule=DATE_RULE_ORIGINAL,
            ),
            _interface(
                f"{prefix}_return", label=f"{noun}退货", method="POST",
                path=f"/api/{prefix}/{{{param}}}/return",
                resolved_path=f"/api/{prefix}/{doc_id}/return",
                target=target, date_rule=DATE_RULE_USER,
            ),
        ]
    if kind in (EntityType.SALE_RETURN.value, EntityType.PURCHASE_RETURN.value):
        return [_unavailable(
            "退货单本身即冲红记录，不提供二次冲红；如退货有误请核对原单并按对应正式流程处理。")]
    if kind == EntityType.BANK_ENTRY.value:
        if root_cause == "cash_flow_voucher_missing":
            if voucher_targets:
                return _voucher_reversal_interfaces(voucher_targets)
            if bank_tx_is_mirror:
                return [_unavailable(
                    "原单为冲红镜像流水，但未定位到仍生效的原凭证；请从凭证入口核对后处理。")]
            return [_interface(
                "bank_recognize", label="确认利息/手续费并生成凭证", method="POST",
                path="/api/bank-transactions/{bank_transaction_id}/recognize",
                resolved_path=f"/api/bank-transactions/{doc_id}/recognize",
                target=target, date_rule=DATE_RULE_ORIGINAL,
                note=(
                    "仅利息收入或银行手续费适用；其他流水请核对原单是否应通过收款/付款/发票等"
                    "正式单据入账，不以平账分录补记。保留原流水与凭证并写入审计日志。"
                ),
            )]
        return [_interface(
            "bank_reverse", label="红冲银行流水", method="POST",
            path="/api/bank-transactions/{bank_transaction_id}/reverse",
            resolved_path=f"/api/bank-transactions/{doc_id}/reverse",
            target=target, date_rule=DATE_RULE_ORIGINAL,
        )]
    if kind == EntityType.CASH_FLOW.value:
        return [_interface(
            "cash_flow_reverse", label="红冲现金流水", method="POST",
            path="/api/cash-flows/transactions/{transaction_id}/reverse",
            resolved_path=f"/api/cash-flows/transactions/{doc_id}/reverse",
            target=target, date_rule=DATE_RULE_ORIGINAL,
        )]
    if kind == EntityType.OPENING_BALANCE.value:
        return [_interface(
            "opening_balance_new", label="新建期初余额更正（按所选日期）", method="POST",
            path="/api/opening-balances",
            resolved_path="/api/opening-balances",
            target=target, date_rule=DATE_RULE_USER,
        )]
    if kind == EntityType.PRODUCT.value:
        return [_interface(
            "inventory_adjust", label="库存盘点调整（按所选日期）", method="PUT",
            path="/api/inventory/{product_id}",
            resolved_path=f"/api/inventory/{doc_id}",
            target=target, date_rule=DATE_RULE_USER,
        )]
    if kind in _AGGREGATE_DOC_KINDS:
        reason = (
            "总账汇总差异不对应单一原单，请按清单中同期的原单差异项逐项走正式接口更正，"
            "不直接改写凭证。"
            if kind == RelatedDocumentKind.LEDGER else
            "该差异为账户/往来汇总层级，不对应单一可冲红原单；请按清单中的原单差异项走对应正式接口更正。"
        )
        return [_unavailable(reason)]
    return [_unavailable(f"未登记原单类型 {kind} 的正式业务接口；请从原单入口核实后按对应流程处理。")]


# ── 数据库侧解析：已冲销状态与可冲红原凭证 ────────────────────────────────


def _active_voucher_targets(db: Any, ledger_id: int, source_type: str,
                            source_id: int) -> list[dict]:
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id).all()
    if not moves:
        return []
    reversed_ids = {
        row[0] for row in db.query(AccountMove.reversed_entry_id).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.is_reversal == True,
            AccountMove.reversed_entry_id.isnot(None),
        ).all()
    }
    return [
        {"move_id": move.id, "name": move.name}
        for move in moves if move.id not in reversed_ids
    ]


def _mirror_voucher_targets(db: Any, account_id: int, anomaly: dict) -> tuple[list[dict], bool]:
    """镜像银行流水缺凭证 → 定位原收付款仍生效的原凭证。返回 (目标, 是否镜像流水)。"""
    doc = _normalize_source_document(anomaly.get("source_document"))
    if doc.get("kind") != EntityType.BANK_ENTRY.value:
        return [], False
    tx = db.query(BankTransaction).filter(
        BankTransaction.id == doc.get("id"),
        BankTransaction.account_id == account_id,
    ).first()
    if tx is None or tx.source_type not in (
            EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        return [], False
    ledger = get_ledger(db, account_id)
    if ledger is None:
        return [], True
    if tx.source_type == EntityType.RECEIPT.value:
        mirror = db.query(Receipt).filter(
            Receipt.id == tx.source_id, Receipt.account_id == account_id).first()
        prefix = "冲销收款 #"
    else:
        mirror = db.query(Payment).filter(
            Payment.id == tx.source_id, Payment.account_id == account_id).first()
        prefix = "冲销付款 #"
    if mirror is None or mirror.amount_l1 is None or mirror.amount_l1 >= 0:
        return [], True
    description = mirror.description or ""
    if not description.startswith(prefix):
        return [], True
    try:
        original_id = int(description.split("#", 1)[1].strip())
    except (IndexError, ValueError):
        return [], True
    return _active_voucher_targets(
        db, ledger.id, tx.source_type, original_id), True


def _resolve_formal_interfaces(db: Any, account_id: int, anomaly: dict) -> list[dict]:
    doc = _normalize_source_document(anomaly.get("source_document"))
    kind = doc.get("kind")
    doc_id = doc.get("id")
    already_reversed = False
    voucher_targets: Optional[list[dict]] = None
    bank_tx_is_mirror = False

    if doc.get("found") is True and kind in (
            EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        model = Receipt if kind == EntityType.RECEIPT.value else Payment
        record = db.query(model).filter(
            model.id == doc_id, model.account_id == account_id).first()
        if record is not None:
            already_reversed = (
                receipt_is_reversed(db, record) if kind == EntityType.RECEIPT.value
                else payment_is_reversed(db, record)
            )
        if already_reversed:
            ledger = get_ledger(db, account_id)
            if ledger is not None:
                voucher_targets = _active_voucher_targets(
                    db, ledger.id, kind, doc_id) or None
    elif doc.get("found") is True and kind == EntityType.BANK_ENTRY.value \
            and anomaly.get("root_cause") == "cash_flow_voucher_missing":
        targets, bank_tx_is_mirror = _mirror_voucher_targets(db, account_id, anomaly)
        voucher_targets = targets or None

    return _formal_interfaces_for(
        anomaly,
        already_reversed=already_reversed,
        voucher_targets=voucher_targets,
        bank_tx_is_mirror=bank_tx_is_mirror,
    )


def _interface_posting_date(db: Any, iface: dict, anomaly: dict) -> Optional[str]:
    """正式接口的实际入账日期：凭证冲红取原凭证日期，其余按原单日期。"""
    if iface.get("available") is not True:
        return None
    if iface.get("date_rule") != DATE_RULE_ORIGINAL:
        return None
    if iface.get("kind") == "voucher_reversal":
        move_id = iface["target"]["id"]
        move = db.query(AccountMove).filter(AccountMove.id == move_id).first()
        if move is None:
            return None
        return _iso_date(move.date_l1)
    doc = _normalize_source_document(anomaly.get("source_document"))
    doc_date = doc.get("date")
    if doc_date is not None:
        return doc_date
    first = anomaly.get("first_anomaly") or {}
    return first.get("earliest_date")


# ── 清单 ──────────────────────────────────────────────────────────────────


def _month_closed(db: Any, account_id: int, month_key: Optional[str]) -> Optional[bool]:
    if not month_key:
        return None
    return bool(is_period_closed(db, account_id, _month_start(month_key)))


def _correction_item(db: Any, account_id: int, anomaly: dict) -> dict:
    first = anomaly.get("first_anomaly") or {}
    interfaces = _resolve_formal_interfaces(db, account_id, anomaly)
    return {
        "key": anomaly.get("key"),
        "section": anomaly.get("section"),
        "section_label": anomaly.get("section_label"),
        "category": anomaly.get("category"),
        "category_label": anomaly.get("category_label"),
        "root_cause": anomaly.get("root_cause"),
        "root_cause_label": anomaly.get("root_cause_label"),
        "status": anomaly.get("status"),
        "first_anomaly_month": anomaly.get("first_anomaly_month"),
        "first_anomaly_date": anomaly.get("first_anomaly_date"),
        "corrected_in_month": anomaly.get("corrected_in_month"),
        "first_anomaly_month_closed": _month_closed(
            db, account_id, anomaly.get("first_anomaly_month")),
        "difference_amount": first.get("difference_amount"),
        "difference_direction": first.get("difference_direction"),
        "difference_direction_label": first.get("difference_direction_label"),
        "expected_value": first.get("expected_value"),
        "actual_value": first.get("actual_value"),
        "actual_display": first.get("actual_display"),
        "missing_actual": first.get("missing_actual"),
        "basis": first.get("basis"),
        "source_document": _normalize_source_document(anomaly.get("source_document")),
        "trace": _normalize_trace(anomaly),
        "handling_entry": first.get("handling_entry"),
        "formal_interfaces": interfaces,
        "months": list(anomaly.get("months") or []),
    }


def build_correction_list(db: Any, account_id: int, *,
                          start_month: Optional[str] = None,
                          end_month: Optional[str] = None) -> dict:
    """只读更正清单：逐项可追溯到原单、行、流水与凭证，并登记正式接口。"""
    replay = replay_history(db, account_id, start_month=start_month, end_month=end_month)
    items = [
        _correction_item(db, account_id, anomaly)
        for anomaly in replay.get("anomalies") or []
    ]
    active = sum(1 for item in items if item["status"] == "active")
    corrected = sum(1 for item in items if item["status"] == "corrected")
    return {
        "check": CHECK_CORRECTION_LIST,
        "check_label": "更正只读清单",
        "read_only": True,
        "writes": [],
        "status": replay.get("status"),
        "ledger": replay.get("ledger"),
        "period": replay.get("period"),
        "summary": {
            "total": len(items),
            "active": active,
            "corrected": corrected,
            "by_section": replay.get("summary", {}).get("by_section"),
            "by_direction": replay.get("summary", {}).get("by_direction"),
        },
        "items": items,
        "coverage": replay.get("coverage"),
        "note": SCOPE_NOTE,
        "ai_instruction": AI_INSTRUCTION,
    }


# ── 预览 ──────────────────────────────────────────────────────────────────


def _find_anomaly(replay: dict, anomaly_key: str) -> dict:
    for anomaly in replay.get("anomalies") or []:
        if anomaly.get("key") == anomaly_key:
            return anomaly
    raise BusinessError(
        code=ErrorCode.CORRECTION_REQUEST_INVALID,
        data={"details": (
            f"未找到差异项（anomaly_key={anomaly_key}），请刷新更正只读清单后再试"
        )},
    )


def _difference_balances(month_record: dict) -> list[dict]:
    rows = []
    for row in month_record.get("balances") or []:
        if row.get("has_difference") is not True:
            continue
        rows.append({
            "key": row.get("key"),
            "label": row.get("label"),
            "opening": row.get("opening"),
            "movement": row.get("movement"),
            "closing": row.get("closing"),
            "expected_closing": row.get("expected_closing"),
            "closing_difference": row.get("closing_difference"),
            "difference_direction": row.get("difference_direction"),
            "difference_direction_label": row.get("difference_direction_label"),
        })
    return rows


def _month_anomaly_state(month_record: dict, anomaly_key: str) -> tuple[str, Optional[str]]:
    for item in month_record.get("items") or []:
        if item.get("key") == anomaly_key:
            return "active", item.get("lifecycle")
    for item in month_record.get("corrected_items") or []:
        if item.get("key") == anomaly_key:
            return "corrected", "corrected"
    return ANOMALY_STATUS_ABSENT, None


def _blocker(code: ErrorCode, message: str, source: str) -> Blocker:
    return {"code": code.value, "message": message, "source": source}


def preview_correction(db: Any, account_id: int, *,
                       anomaly_key: str,
                       correction_date: Optional[date] = None,
                       end_month: Optional[str] = None,
                       formal_kind: Optional[str] = None) -> dict:
    """更正前后影响预览（只读）：不改日期、不加平账分录、已结账月份不直接回写。"""
    replay = replay_history(db, account_id, end_month=end_month)
    anomaly = _find_anomaly(replay, anomaly_key)
    first = anomaly.get("first_anomaly") or {}
    interfaces = _resolve_formal_interfaces(db, account_id, anomaly)
    available = [row for row in interfaces if row.get("available") is True]
    if formal_kind is not None:
        matched = [row for row in available if row.get("kind") == formal_kind]
        if not matched:
            names = "、".join(row.get("kind") for row in available) or "无"
            raise BusinessError(
                code=ErrorCode.CORRECTION_REQUEST_INVALID,
                data={"details": (
                    f"未登记该正式接口或当前不可用：{formal_kind}；可用接口：{names}"
                )},
            )
        primary = matched[0]
    else:
        primary = available[0] if available else None

    first_anomaly_month = anomaly.get("first_anomaly_month")
    first_anomaly_date = anomaly.get("first_anomaly_date")
    output_months = [row["month"] for row in replay.get("months") or []]
    if end_month and first_anomaly_month and end_month < first_anomaly_month:
        raise BusinessError(
            code=ErrorCode.CORRECTION_REQUEST_INVALID,
            data={"details": "结束月份不能早于首次异常月份"},
        )
    affected_months = [
        month for month in output_months
        if first_anomaly_month is None or month >= first_anomaly_month
    ]

    blockers: list[dict] = []
    if anomaly.get("status") == "corrected":
        blockers.append(_blocker(
            ErrorCode.CORRECTION_BLOCKED,
            f"该差异已更正（更正月份 {anomaly.get('corrected_in_month')}），无需重复处理",
            "services.history_replay.replay_history",
        ))
    if primary is None:
        reason = interfaces[0].get("reason") if interfaces else "未登记正式业务接口"
        blockers.append(_blocker(
            ErrorCode.CORRECTION_BLOCKED,
            f"正式业务接口不可用：{reason}",
            "services.correction_flow.formal_interfaces",
        ))

    posting: Optional[date] = None
    date_source: Optional[str] = None
    if primary is not None:
        date_rule = primary.get("date_rule")
        date_source = date_rule
        if date_rule == DATE_RULE_USER:
            if correction_date is None:
                raise BusinessError(
                    code=ErrorCode.CORRECTION_REQUEST_INVALID,
                    data={"details": (
                        "该正式接口需要明确指定更正日期（correction_date），"
                        "系统不自动选日期"
                    )},
                )
            posting = correction_date
        else:
            raw_posting = _interface_posting_date(db, primary, anomaly)
            if raw_posting is None:
                blockers.append(_blocker(
                    ErrorCode.CORRECTION_BLOCKED,
                    "原单缺少业务日期，无法判断是否已月结；系统不自动改日期",
                    "services.correction_flow.interface_posting_date",
                ))
            else:
                posting = date.fromisoformat(raw_posting)
                if correction_date is not None and correction_date != posting:
                    blockers.append(_blocker(
                        ErrorCode.CORRECTION_BLOCKED,
                        f"正式接口按原单日期 {posting.isoformat()} 入账，"
                        f"与传入更正日期 {correction_date.isoformat()} 不一致；"
                        "系统不自动改日期，请按原单日期预览或选择支持指定日期的正式流程",
                        "services.correction_flow.interface_posting_date",
                    ))
        if posting is not None and first_anomaly_date:
            if posting < date.fromisoformat(first_anomaly_date):
                blockers.append(_blocker(
                    ErrorCode.CORRECTION_BLOCKED,
                    f"更正日期 {posting.isoformat()} 早于首次异常日期 {first_anomaly_date}，"
                    "不能倒算到异常发生前；系统不自动改日期",
                    "services.history_replay.replay_history",
                ))
        if posting is not None and is_period_closed(db, account_id, posting):
            label = period_label(posting)
            blockers.append(_blocker(
                ErrorCode.PERIOD_CLOSED,
                f"期间 {label} 已月结，已结账月份不直接回写；系统不自动改日期、"
                "不自动添加平账分录；请先反月结或按正式流程处理",
                "services.accounting_periods.is_period_closed",
            ))

    allowed = not blockers
    posting_iso = posting.isoformat() if posting is not None else None
    posting_month = posting.strftime("%Y-%m") if posting is not None else None

    months_by_key = {row["month"]: row for row in replay.get("months") or []}
    closed_months = [
        month for month in affected_months
        if _month_closed(db, account_id, month) is True
    ]

    before_months = []
    after_months = []
    for month in affected_months:
        record = months_by_key[month]
        state, lifecycle = _month_anomaly_state(record, anomaly_key)
        closed = month in closed_months
        before_months.append({
            "month": month,
            "closed": closed,
            "status": record.get("status"),
            "anomaly_state": state,
            "lifecycle": lifecycle,
            "active_differences": len(record.get("items") or []),
            "balance_differences": len(_difference_balances(record)),
            "pending": len(record.get("pending_items") or []),
            "difference_balances": _difference_balances(record),
        })
        if posting_month is None:
            after_months.append({
                "month": month,
                "closed": closed,
                "changed": None,
                "needs_recheck": None,
                "anomaly_state_after": state,
                "note": "无法确定入账日期，不能给出更正后影响",
            })
        elif month < posting_month:
            after_months.append({
                "month": month,
                "closed": closed,
                "changed": False,
                "needs_recheck": False,
                "anomaly_state_after": state,
                "note": f"更正记入 {posting_month}，不回改此前月份",
            })
        else:
            after_months.append({
                "month": month,
                "closed": closed,
                "changed": True,
                "needs_recheck": True,
                "anomaly_state_after": "cleared",
                "note": (
                    f"更正记入 {posting_month}；本差异项按正式接口更正后归零，"
                    "科目余额与月份状态以复核结果为准（预览不模拟写入）"
                ),
            })

    recheck_months = [
        month for month in affected_months
        if posting_month is not None and month >= posting_month
    ]

    expected_value = first.get("expected_value")
    if expected_value is not None and primary is not None:
        anomaly_resolved = True
        projected_difference = "0.00"
        projected_actual = expected_value
        projected_note = "按正式接口更正后，本差异项实际值回到应有值，差额归零"
    elif expected_value is None:
        anomaly_resolved = None
        projected_difference = None
        projected_actual = None
        projected_note = "本差异项未登记应有值，更正后是否归零以复核结果为准"
    else:
        anomaly_resolved = None
        projected_difference = None
        projected_actual = None
        projected_note = "未登记可用正式业务接口，不能给出更正后归零预览"

    difference_before = first.get("difference_amount")
    return {
        "check": CHECK_CORRECTION_PREVIEW,
        "check_label": "更正前后影响预览",
        "read_only": True,
        "writes": [],
        "ledger": replay.get("ledger"),
        "period": replay.get("period"),
        "anomaly_key": anomaly_key,
        "formal_kind": primary.get("kind") if primary is not None else None,
        "allowed": allowed,
        "blocked": not allowed,
        "blockers": blockers,
        "requires_confirmation": True,
        "date_adjusted": False,
        "auto_balancing_entry": False,
        "correction_date": correction_date.isoformat() if correction_date else None,
        "posting_date": posting_iso,
        "posting_month": posting_month,
        "date_source": date_source,
        "date_source_label": DATE_SOURCE_LABELS.get(date_source) if date_source else None,
        "formal_interfaces": interfaces,
        "source_document": _normalize_source_document(anomaly.get("source_document")),
        "trace": _normalize_trace(anomaly),
        "before": {
            "anomaly": {
                "key": anomaly.get("key"),
                "section": anomaly.get("section"),
                "section_label": anomaly.get("section_label"),
                "category": anomaly.get("category"),
                "category_label": anomaly.get("category_label"),
                "root_cause": anomaly.get("root_cause"),
                "root_cause_label": anomaly.get("root_cause_label"),
                "status": anomaly.get("status"),
                "first_anomaly_month": first_anomaly_month,
                "first_anomaly_date": first_anomaly_date,
                "corrected_in_month": anomaly.get("corrected_in_month"),
                "expected_value": expected_value,
                "actual_value": first.get("actual_value"),
                "actual_display": first.get("actual_display"),
                "missing_actual": first.get("missing_actual"),
                "difference_amount": difference_before,
                "difference_direction": first.get("difference_direction"),
                "difference_direction_label": first.get("difference_direction_label"),
                "basis": first.get("basis"),
            },
            "months": before_months,
        },
        "after": {
            "applicable": allowed,
            "anomaly_resolved": anomaly_resolved,
            "expected_value": expected_value,
            "actual_value_after": projected_actual,
            "difference_amount": projected_difference,
            "difference_direction": None,
            "difference_direction_label": None,
            "projection_note": projected_note,
            "months": after_months,
            "note": PREVIEW_NOTE,
        },
        "affected_months": affected_months,
        "recheck_months": recheck_months,
        "closed_months": closed_months,
        "recheck": {
            "endpoint": "/api/accounting/correction-recheck",
            "params": {
                "anomaly_key": anomaly_key,
                "correction_month": posting_month,
                "end_month": end_month,
            },
        },
        "note": PREVIEW_NOTE,
        "ai_instruction": AI_INSTRUCTION,
    }


# ── 更正后复核 ────────────────────────────────────────────────────────────


def _money_text(value: Any) -> str:
    return str(to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP))


def _month_of(value: Any) -> Optional[str]:
    day = _iso_date(value)
    return day[:7] if day else None


def _parse_anomaly_key(anomaly_key: str) -> Optional[dict]:
    parts = str(anomaly_key or "").split(":")
    if len(parts) < 4:
        return None
    try:
        source_id = int(parts[3])
    except (TypeError, ValueError):
        return None
    return {
        "section": parts[0],
        "category": parts[1],
        "source_kind": parts[2],
        "source_id": source_id,
        "key_suffix": ":".join(parts[4:]) if len(parts) > 4 else "",
    }


def _invalid_anomaly_key(anomaly_key: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.CORRECTION_REQUEST_INVALID,
        data={"details": (
            f"未找到差异项（anomaly_key={anomaly_key}），请刷新更正只读清单后再试"
        )},
    )


def _move_view(move: AccountMove) -> dict:
    return {
        "id": move.id,
        "name": move.name,
        "date": _iso_date(move.date_l1),
        "state": move.state,
        "ledger_id": move.ledger_id,
        "source_type": move.source_type,
        "source_id": move.source_id,
        "is_reversal": bool(move.is_reversal),
        "reversed_entry_id": move.reversed_entry_id,
    }


def _lines_exact_reversal(db: Any, original_id: int, reversal_id: int) -> bool:
    original = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == original_id).all()
    reversal = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == reversal_id).all()
    if not original or len(original) != len(reversal):
        return False
    expected = sorted(
        (line.ledger_account_id, to_decimal(line.credit_l2), to_decimal(line.debit_l2))
        for line in original
    )
    actual = sorted(
        (line.ledger_account_id, to_decimal(line.debit_l2), to_decimal(line.credit_l2))
        for line in reversal
    )
    return actual == expected


def _account_side(db: Any, move_id: int, code: str, side: str) -> Decimal:
    rows = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMoveLine.move_id == move_id,
        LedgerAccount.code == code,
    ).all()
    index = 0 if side == "debit" else 1
    return sum((to_decimal(row[index]) for row in rows), Decimal("0"))


def _mirror_original_id(description: Optional[str], prefix: str) -> Optional[int]:
    if not description or not description.startswith(prefix):
        return None
    try:
        return int(description.split("#", 1)[1].strip())
    except (IndexError, TypeError, ValueError):
        return None


def _ref_dicts(pairs: list) -> list:
    refs = []
    for source_type, source_id in pairs:
        ref = SourceRef.of(source_type, source_id)
        if ref is not None:
            refs.append(ref.to_dict())
    return refs


def _verify_receipt_voucher_resolution(
    db: Any, account_id: int, ledger: Any, key_info: dict,
) -> tuple:
    """核实收款凭证冲红：原单、原凭证、冲红关联、金额方向、账本与业务日期。

    返回 (True, 依据, None) / (False, None, 原因) / (None, None, None)。
    None 表示键指向的来源在本账套找不到，由调用方按无效键处理。
    """
    if key_info.get("source_kind") != EntityType.RECEIPT.value:
        return None, None, None
    receipt = db.query(Receipt).filter(
        Receipt.id == key_info.get("source_id"),
        Receipt.account_id == account_id,
    ).first()
    if receipt is None:
        return None, None, None
    source_document = {
        "kind": EntityType.RECEIPT.value,
        "kind_label": "收款记录",
        "id": receipt.id,
        "no": f"收款 #{receipt.id}",
        "date": _iso_date(receipt.receipt_date_l1),
        "route": "/funds/transactions",
    }
    if to_decimal(receipt.amount_l1) < 0:
        return False, None, "该差异键指向冲销镜像收款，不是原收款凭证差异"
    if ledger is None:
        return False, None, "本账套尚未建立总账，无法核实原凭证与冲红关系"
    mirror = db.query(Receipt).filter(
        Receipt.account_id == account_id,
        Receipt.amount_l1 < 0,
        Receipt.description == f"冲销收款 #{receipt.id}",
    ).order_by(Receipt.id.asc()).first()
    if mirror is None:
        return False, None, "未找到该收款的冲销记录，不能凭查询为空认定已清除"
    originals = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt.id,
        AccountMove.is_reversal == False,  # noqa: E712
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not originals:
        return False, None, "未找到已过账的原收款凭证，无法核实冲红关系"
    original = originals[-1]
    reversals = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.is_reversal == True,  # noqa: E712
        AccountMove.reversed_entry_id == original.id,
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not reversals:
        return False, None, "原收款凭证仍生效或未找到已过账的冲红凭证，冲红未生效"
    reversal = reversals[-1]
    if (
        reversal.reversed_entry_id != original.id
        or reversal.source_type != EntityType.RECEIPT.value
        or reversal.source_id != receipt.id
    ):
        return False, None, "冲红凭证与原收款凭证来源不一致"
    amount_ok = (
        _lines_exact_reversal(db, original.id, reversal.id)
        and abs(
            _account_side(db, original.id, ACCOUNTS_RECEIVABLE, "credit")
            - to_decimal(receipt.amount_l1)
        ) <= MONEY_TOLERANCE
    )
    if not amount_ok:
        return False, None, "冲红凭证金额方向与原凭证不互为相反"
    if original.ledger_id != ledger.id or reversal.ledger_id != ledger.id:
        return False, None, "原凭证或冲红凭证不属于当前账套总账"
    if (
        original.date_l1 is None or reversal.date_l1 is None
        or reversal.date_l1 < original.date_l1
    ):
        return False, None, "冲红凭证缺少业务日期或日期早于原凭证"
    resolved_month = _month_of(reversal.date_l1)
    affected_months = sorted({
        month for month in (
            _month_of(original.date_l1),
            _month_of(reversal.date_l1),
            _month_of(mirror.receipt_date_l1),
        ) if month
    })
    section = key_info.get("section") or CATEGORY_SPECS["receipt_voucher"]["section"]
    object_key = key_info.get("key") or (
        f"{section}:receipt_voucher:{EntityType.RECEIPT.value}:{receipt.id}"
    )
    evidence = {
        "checked_month": resolved_month,
        "as_of": _iso_date(reversal.date_l1),
        "scope": "原收款凭证与已过账冲红凭证逐笔核对",
        "object": {
            "key": object_key,
            "section": section,
            "category": "receipt_voucher",
            "source_kind": EntityType.RECEIPT.value,
            "source_id": receipt.id,
        },
        "evidence_identity": "independent",
        "outcome": "verified_resolved",
        "basis": "reversal_recheck",
        "category": "receipt_voucher",
        "source_document": source_document,
        "original_voucher": _move_view(original),
        "reversal_voucher": _move_view(reversal),
        "amount": _money_text(receipt.amount_l1),
        "direction": "reversed",
        "ledger_id": ledger.id,
        "business_date": _iso_date(original.date_l1),
        "reversal_date": _iso_date(reversal.date_l1),
        "resolved_month": resolved_month,
        "affected_months": affected_months,
        "checks": {
            "source_found": True,
            "voucher_link": True,
            "amount_direction": True,
            "ledger": True,
            "business_date": True,
            "affected_months": bool(affected_months),
        },
        "source_refs": _ref_dicts([(EntityType.RECEIPT.value, receipt.id)]),
        "conclusion": "原收款凭证已由已过账冲红凭证反向，金额方向一致，原凭证保留",
    }
    return True, evidence, None


def _verify_cash_flow_voucher_missing(
    db: Any, account_id: int, ledger: Any, key_info: dict,
) -> tuple:
    """核实已确认分类流水缺凭证：逐项区分冲销镜像流水与独立流水。"""
    kind = key_info.get("source_kind")
    source_id = key_info.get("source_id")
    category = "cash_flow_voucher_missing"
    section = key_info.get("section") or CATEGORY_SPECS[category]["section"]
    mirror_receipt = None
    if kind == EntityType.BANK_ENTRY.value:
        tx = db.query(BankTransaction).filter(
            BankTransaction.id == source_id,
            BankTransaction.account_id == account_id,
        ).first()
        if tx is None:
            return None, None, None
        source_document = {
            "kind": kind,
            "kind_label": "银行流水",
            "id": tx.id,
            "no": tx.reference_no or f"银行流水 #{tx.id}",
            "date": _iso_date(tx.transaction_date_l1),
            "route": "/bank-accounts",
        }
        amount = to_decimal(tx.amount_l1)
        direction = tx.transaction_type
        flow_date = tx.transaction_date_l1
        account_code = BANK_DEPOSITS
        if tx.source_type == EntityType.RECEIPT.value and tx.source_id is not None:
            doc = db.query(Receipt).filter(
                Receipt.id == tx.source_id,
                Receipt.account_id == account_id,
            ).first()
            if doc is not None and to_decimal(doc.amount_l1) < 0:
                mirror_receipt = doc
    elif kind == EntityType.CASH_FLOW.value:
        flow = db.query(CashFlowTransaction).filter(
            CashFlowTransaction.id == source_id,
            CashFlowTransaction.account_id == account_id,
        ).first()
        if flow is None:
            return None, None, None
        source_document = {
            "kind": kind,
            "kind_label": "现金流水",
            "id": flow.id,
            "no": f"现金流水 #{flow.id}",
            "date": _iso_date(flow.transaction_date_l1),
            "route": "/cash-flows",
        }
        amount = to_decimal(flow.amount_l1)
        direction = flow.type
        flow_date = flow.transaction_date_l1
        account_code = CASH_ON_HAND
    else:
        return None, None, None
    if ledger is None:
        return False, None, "本账套尚未建立总账，无法核实流水与凭证关系"
    object_key = key_info.get("key") or f"{section}:{category}:{kind}:{source_id}"
    base = {
        "scope": "已确认分类流水与对应凭证逐笔核对",
        "object": {
            "key": object_key,
            "section": section,
            "category": category,
            "source_kind": kind,
            "source_id": source_id,
        },
        "evidence_identity": "independent",
        "outcome": "verified_resolved",
        "basis": "reversal_recheck",
        "category": category,
        "source_document": source_document,
        "amount": _money_text(amount),
        "direction": direction,
        "ledger_id": ledger.id,
    }
    flow_view = {
        "kind": kind,
        "id": source_id,
        "date": _iso_date(flow_date),
        "direction": direction,
        "amount": _money_text(amount),
    }
    if mirror_receipt is not None:
        original_id = _mirror_original_id(mirror_receipt.description, "冲销收款 #")
        if original_id is None:
            return False, None, "镜像收款缺少原收款标识，无法核实冲红关系"
        verified, receipt_evidence, reason = _verify_receipt_voucher_resolution(
            db, account_id, ledger, {
                "section": section,
                "source_kind": EntityType.RECEIPT.value,
                "source_id": original_id,
            })
        if verified is None:
            return False, None, "未找到镜像收款对应的原收款记录，无法核实冲红关系"
        if not verified:
            return False, None, reason or "原收款凭证冲红关系未核实"
        original_move_id = receipt_evidence["original_voucher"]["id"]
        reversal_move_id = receipt_evidence["reversal_voucher"]["id"]
        bank_in = _account_side(db, original_move_id, account_code, "debit")
        bank_out = _account_side(db, reversal_move_id, account_code, "credit")
        amount_ok = (
            direction == "outflow"
            and abs(amount - abs(to_decimal(mirror_receipt.amount_l1)))
            <= MONEY_TOLERANCE
            and abs(bank_in - amount) <= MONEY_TOLERANCE
            and abs(bank_out - amount) <= MONEY_TOLERANCE
        )
        if not amount_ok:
            return False, None, "镜像流水方向金额与原收款凭证及冲红凭证不一致"
        original_date = receipt_evidence.get("business_date")
        reversal_date = receipt_evidence.get("reversal_date")
        if (
            _iso_date(flow_date) != original_date
            or reversal_date is None or original_date is None
            or reversal_date < original_date
        ):
            return False, None, "镜像流水业务日期与原收款凭证日期不一致"
        resolved_month = receipt_evidence.get("resolved_month")
        evidence = {
            **base,
            "checked_month": resolved_month,
            "as_of": reversal_date,
            "flow": flow_view,
            "mirror_receipt": {
                "id": mirror_receipt.id,
                "original_receipt_id": original_id,
                "amount": _money_text(mirror_receipt.amount_l1),
            },
            "original_voucher": receipt_evidence["original_voucher"],
            "reversal_voucher": receipt_evidence["reversal_voucher"],
            "business_date": receipt_evidence.get("business_date"),
            "reversal_date": reversal_date,
            "resolved_month": resolved_month,
            "affected_months": receipt_evidence.get("affected_months") or [],
            "checks": {
                "source_found": True,
                "voucher_link": True,
                "amount_direction": True,
                "ledger": True,
                "business_date": True,
                "affected_months": bool(receipt_evidence.get("affected_months")),
            },
            "source_refs": receipt_evidence.get("source_refs") or [],
            "conclusion": (
                "冲销镜像流水已对应原收款凭证的已过账冲红凭证，"
                "方向金额与业务日期一致"
            ),
        }
        return True, evidence, None
    vouchers = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == kind,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,  # noqa: E712
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()
    if not vouchers:
        return False, None, "未找到该流水的已过账凭证，不能凭查询为空认定已清除"
    voucher = vouchers[-1]
    if direction == "inflow":
        side_ok = abs(
            _account_side(db, voucher.id, account_code, "debit") - amount
        ) <= MONEY_TOLERANCE
    else:
        side_ok = abs(
            _account_side(db, voucher.id, account_code, "credit") - amount
        ) <= MONEY_TOLERANCE
    if not side_ok:
        return False, None, "凭证金额方向与流水方向金额不一致"
    if _iso_date(voucher.date_l1) != _iso_date(flow_date):
        return False, None, "凭证业务日期与流水日期不一致"
    resolved_month = _month_of(voucher.date_l1)
    evidence = {
        **base,
        "checked_month": resolved_month,
        "as_of": _iso_date(voucher.date_l1),
        "flow": flow_view,
        "voucher": _move_view(voucher),
        "business_date": _iso_date(voucher.date_l1),
        "resolved_month": resolved_month,
        "affected_months": sorted({
            month for month in (_month_of(voucher.date_l1), _month_of(flow_date))
            if month
        }),
        "checks": {
            "source_found": True,
            "voucher_link": True,
            "amount_direction": True,
            "ledger": True,
            "business_date": True,
            "affected_months": True,
        },
        "source_refs": _ref_dicts([(kind, source_id)]),
        "conclusion": "该流水已生成已过账凭证，金额方向与业务日期一致",
    }
    return True, evidence, None


def _verify_reversal_resolution(
    db: Any, account_id: int, ledger: Any, anomaly_key: str,
) -> tuple:
    key_info = _parse_anomaly_key(anomaly_key)
    if key_info is None or key_info["category"] not in REVERSAL_RECHECK_CATEGORIES:
        return None, None, None
    key_info["key"] = anomaly_key
    if key_info["category"] == "receipt_voucher":
        return _verify_receipt_voucher_resolution(db, account_id, ledger, key_info)
    if key_info["source_kind"] not in (
        EntityType.BANK_ENTRY.value, EntityType.CASH_FLOW.value,
    ):
        return None, None, None
    return _verify_cash_flow_voucher_missing(db, account_id, ledger, key_info)


def _source_exists(db: Any, account_id: int, key_info: dict) -> bool:
    kind = key_info.get("source_kind")
    source_id = key_info.get("source_id")
    if kind == EntityType.RECEIPT.value:
        return db.query(Receipt.id).filter(
            Receipt.id == source_id,
            Receipt.account_id == account_id,
        ).first() is not None
    if kind == EntityType.PAYMENT.value:
        return db.query(Payment.id).filter(
            Payment.id == source_id,
            Payment.account_id == account_id,
        ).first() is not None
    if kind == EntityType.BANK_ENTRY.value:
        return db.query(BankTransaction.id).filter(
            BankTransaction.id == source_id,
            BankTransaction.account_id == account_id,
        ).first() is not None
    if kind == EntityType.CASH_FLOW.value:
        return db.query(CashFlowTransaction.id).filter(
            CashFlowTransaction.id == source_id,
            CashFlowTransaction.account_id == account_id,
        ).first() is not None
    if kind == RelatedDocumentKind.LEDGER:
        ledger = get_ledger(db, account_id)
        return ledger is not None and ledger.id == source_id
    return False


def _lookback_anomaly(
    db: Any, account_id: int, anomaly_key: str, end_month: Optional[str],
) -> Optional[dict]:
    """请求范围内没看到键时向前回查历史，只用于取证，不扩大输出月份。"""
    try:
        replay = replay_history(db, account_id, end_month=end_month)
    except BusinessError:
        return None
    for row in replay.get("anomalies") or []:
        if row.get("key") == anomaly_key:
            return row
    return None


def _whole_ledger_release(db: Any, account_id: int, month: Optional[str]) -> dict:
    """全账是否可结：与月结预检同一口径，与本差异项是否清除分开输出。"""
    note = (
        "全账是否可结以月结预检为准，与本差异项是否清除分开输出；"
        "原项解除后仍有其他错误时继续阻断。"
    )
    if month is None:
        return {
            "month": None, "can_close": None, "closed": None,
            "blockers": [], "error": None, "note": note,
        }
    try:
        from commands.month_end_preview import preview_month_close
        preview = preview_month_close(db, account_id, month)
    except BusinessError as error:
        return {
            "month": month, "can_close": None, "closed": None,
            "blockers": [], "error": f"月结预检读取失败：{error.message}",
            "note": note,
        }
    except Exception:  # noqa: BLE001 - 异常原文不进用户文案（Error-AP1）
        return {
            "month": month, "can_close": None, "closed": None,
            "blockers": [], "error": "月结预检读取失败：数据读取失败",
            "note": note,
        }
    return {
        "month": month,
        "can_close": bool(preview.get("can_close")),
        "closed": (preview.get("closed_state") or {}).get("closed"),
        "blockers": [
            {
                "code": row.get("code"),
                "message": row.get("message"),
                "condition": row.get("condition"),
            }
            for row in preview.get("blockers") or []
        ],
        "error": None,
        "note": note,
    }


def recheck_correction(db: Any, account_id: int, *,
                       anomaly_key: str,
                       correction_month: Optional[str] = None,
                       start_month: Optional[str] = None,
                       end_month: Optional[str] = None) -> dict:
    """更正后复核受影响的后续月份（只读）。

    差异键仍在历史回放里时按逐月规则返回；范围内没看到键只说明本次没看到，
    必须回查有效来源，核实原凭证与冲红关联、金额方向、账本、业务日期和受影响
    月份后才允许返回已清除。未知键按无效键校验，证据不足返回未复核。
    """
    for value in (correction_month, start_month, end_month):
        if value is not None:
            _month_start(value)
    if (
        start_month is not None and end_month is not None
        and _month_start(start_month) > _month_start(end_month)
    ):
        raise BusinessError(
            code=ErrorCode.CORRECTION_REQUEST_INVALID,
            data={"details": "开始月份不能晚于结束月份"},
        )
    replay = replay_history(db, account_id, start_month=start_month, end_month=end_month)
    output_months = [row["month"] for row in replay.get("months") or []]
    anomalies = {row["key"]: row for row in replay.get("anomalies") or []}
    anomaly = anomalies.get(anomaly_key)
    lookback_used = False
    if anomaly is None:
        historical = _lookback_anomaly(db, account_id, anomaly_key, end_month)
        if historical is not None:
            anomaly = historical
            lookback_used = True

    ledger = get_ledger(db, account_id)
    evidence = None
    evidence_status = "none"
    unreviewed_reason = None
    cleared_in_month = None
    if anomaly is not None:
        anomaly_status = anomaly.get("status")
        if anomaly_status == "corrected":
            cleared_in_month = anomaly.get("corrected_in_month")
            category = anomaly.get("category")
            if category in REVERSAL_RECHECK_CATEGORIES:
                verified, evidence, reason = _verify_reversal_resolution(
                    db, account_id, ledger, anomaly_key)
                if verified is True:
                    evidence_status = "verified"
                    if evidence.get("resolved_month") is not None:
                        cleared_in_month = evidence["resolved_month"]
                else:
                    anomaly_status = ANOMALY_STATUS_UNREVIEWED
                    cleared_in_month = None
                    evidence_status = "insufficient"
                    unreviewed_reason = reason or "未找到可核实的来源，无法确认已清除"
            else:
                resolution = anomaly.get("resolution_evidence")
                strict = is_object_evidence_category(category)
                if strict:
                    valid = (
                        bool(resolution)
                        and resolution.get("basis") == "object_evidence"
                        and resolution.get("evidence_identity") == "independent"
                        and resolution.get("object")
                        and resolution.get("expected") is not None
                        and resolution.get("actual") is not None
                    )
                else:
                    valid = (
                        bool(resolution)
                        and resolution.get("evidence_identity") == "independent"
                        and resolution.get("object")
                    )
                if valid:
                    evidence = resolution
                    evidence_status = "verified"
                else:
                    anomaly_status = ANOMALY_STATUS_UNREVIEWED
                    cleared_in_month = None
                    evidence_status = "insufficient"
                    unreviewed_reason = "历史回放未提供该差异项的独立解除依据，未复核"
        elif anomaly_status == "active":
            unreviewed_reason = anomaly.get("unreviewed_reason")
        else:
            anomaly_status = ANOMALY_STATUS_UNREVIEWED
            evidence_status = "insufficient"
            unreviewed_reason = "历史回放未给出可核实的差异状态，未复核"
    else:
        key_info = _parse_anomaly_key(anomaly_key)
        if key_info is None or key_info["category"] not in CATEGORY_SPECS:
            raise _invalid_anomaly_key(anomaly_key)
        key_info["key"] = anomaly_key
        category = key_info["category"]
        if category in REVERSAL_RECHECK_CATEGORIES:
            verified, evidence, reason = _verify_reversal_resolution(
                db, account_id, ledger, anomaly_key)
            if verified is None:
                raise _invalid_anomaly_key(anomaly_key)
            if verified:
                anomaly_status = ANOMALY_STATUS_ABSENT
                cleared_in_month = evidence.get("resolved_month")
                evidence_status = "verified"
            else:
                anomaly_status = ANOMALY_STATUS_UNREVIEWED
                evidence_status = "insufficient"
                unreviewed_reason = reason or "来源存在但未找到有效解除依据，未复核"
        else:
            if not _source_exists(db, account_id, key_info):
                raise _invalid_anomaly_key(anomaly_key)
            anomaly_status = ANOMALY_STATUS_UNREVIEWED
            evidence_status = "insufficient"
            unreviewed_reason = (
                "未在历史回放中找到该差异项，缺少可核实的解除依据，"
                "不能凭查询结果为空认定已清除"
            )

    if correction_month is not None:
        recheck_start = correction_month
    elif cleared_in_month is not None:
        recheck_start = cleared_in_month
    elif anomaly is not None and anomaly.get("first_anomaly_month"):
        recheck_start = anomaly.get("first_anomaly_month")
    elif start_month is not None:
        recheck_start = start_month
    else:
        recheck_start = output_months[0] if output_months else None

    if recheck_start is not None and output_months and recheck_start > output_months[-1]:
        raise BusinessError(
            code=ErrorCode.CORRECTION_REQUEST_INVALID,
            data={"details": "复核起始月份晚于复核结束月份"},
        )

    recheck_rows = []
    for record in replay.get("months") or []:
        month = record["month"]
        if recheck_start is not None and month < recheck_start:
            continue
        state, lifecycle = _month_anomaly_state(record, anomaly_key)
        closing_diffs = sum(
            1 for row in record.get("balances") or []
            if row.get("closing_difference") not in (None, "0.00")
        )
        recheck_rows.append({
            "month": month,
            "closed": bool(_month_closed(db, account_id, month)),
            "status": record.get("status"),
            "anomaly_state": state,
            "lifecycle": lifecycle,
            "active_differences": len(record.get("items") or []),
            "balance_differences": len(_difference_balances(record)),
            "closing_balance_differences": closing_diffs,
            "pending": len(record.get("pending_items") or []),
            "active_keys": [item.get("key") for item in record.get("items") or []],
            "needs_recheck": True,
        })

    if recheck_rows:
        latest_record = {
            row["month"]: row for row in replay.get("months") or []
        }[recheck_rows[-1]["month"]]
        remaining = {
            "month": recheck_rows[-1]["month"],
            "active_differences": len(latest_record.get("items") or []),
            "closing_balance_differences": recheck_rows[-1]["closing_balance_differences"],
            "pending": len(latest_record.get("pending_items") or []),
            "active_keys": [
                item.get("key") for item in latest_record.get("items") or []
            ],
        }
    else:
        remaining = {
            "month": None,
            "active_differences": None,
            "closing_balance_differences": None,
            "pending": None,
            "active_keys": [],
        }

    if (
        not recheck_rows
        and anomaly_status in ("corrected", ANOMALY_STATUS_ABSENT)
        and evidence_status == "verified"
    ):
        anomaly_status = ANOMALY_STATUS_UNREVIEWED
        evidence_status = "insufficient"
        cleared_in_month = None
        unreviewed_reason = "复核范围为空，不能凭查询结果为空认定已清除"

    active_in_recheck = any(row["anomaly_state"] == "active" for row in recheck_rows)
    anomaly_cleared = (
        anomaly_status in ("corrected", ANOMALY_STATUS_ABSENT)
        and evidence_status == "verified"
        and not active_in_recheck
        and bool(recheck_rows)
    )
    if anomaly_status == ANOMALY_STATUS_UNREVIEWED:
        status = RECHECK_UNREVIEWED
    elif not anomaly_cleared:
        status = RECHECK_STILL_ACTIVE
    elif (
        remaining["active_differences"] == 0
        and remaining["closing_balance_differences"] == 0
        and remaining["pending"] == 0
    ):
        status = RECHECK_CLEARED
    else:
        status = RECHECK_CLEARED_WITH_REMAINING

    if anomaly_status == "corrected":
        note = (
            f"原差异已在 {cleared_in_month} 更正；复核只覆盖受影响的后续月份，"
            "更早月份不回改。"
        )
    elif anomaly_status == ANOMALY_STATUS_ABSENT:
        note = (
            f"已核实原凭证与冲红关系，原差异在 {cleared_in_month} 前已消除；"
            "复核只列出请求范围内的月份，不扩大用户看到的月份。"
        )
    elif anomaly_status == ANOMALY_STATUS_UNREVIEWED:
        note = f"未复核：{unreviewed_reason}"
    elif unreviewed_reason:
        note = (
            f"该差异在复核月份内仍存在（{unreviewed_reason}）；"
            "请按正式业务接口更正后重新复核。"
        )
    else:
        note = "该差异在复核月份内仍存在；请按正式业务接口更正后重新复核。"

    latest_month = (
        recheck_rows[-1]["month"] if recheck_rows
        else (output_months[-1] if output_months else None)
    )
    whole_ledger = _whole_ledger_release(db, account_id, latest_month)

    return {
        "check": CHECK_CORRECTION_RECHECK,
        "check_label": "更正后复核",
        "read_only": True,
        "writes": [],
        "ledger": replay.get("ledger"),
        "period": replay.get("period"),
        "anomaly_key": anomaly_key,
        "anomaly_status": anomaly_status,
        "anomaly_status_label": ANOMALY_STATUS_LABELS[anomaly_status],
        "anomaly_cleared": anomaly_cleared,
        "item_cleared": anomaly_cleared,
        "cleared_in_month": cleared_in_month,
        "evidence_status": evidence_status,
        "resolution_evidence": evidence,
        "unreviewed_reason": unreviewed_reason,
        "lookback_used": lookback_used,
        "correction_month": correction_month,
        "correction_month_matches_evidence": (
            correction_month == cleared_in_month
            if correction_month is not None and cleared_in_month is not None
            else None
        ),
        "recheck_start_month": recheck_start,
        "recheck_months": recheck_rows,
        "remaining": remaining,
        "ledger_ready": whole_ledger["can_close"],
        "ledger_ready_month": whole_ledger["month"],
        "ledger_closed": whole_ledger["closed"],
        "ledger_blockers": whole_ledger["blockers"],
        "ledger_ready_error": whole_ledger["error"],
        "ledger_ready_note": whole_ledger["note"],
        "status": status,
        "status_label": RECHECK_STATUS_LABELS[status],
        "note": note,
        "ai_instruction": AI_INSTRUCTION,
    }
