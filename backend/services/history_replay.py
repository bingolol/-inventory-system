"""历史只读清单：按月份回放，区分当期新增、历史结转和已更正。

口径：
- 从最早业务月份起逐月以当月末为截止日重放跨单据独立核对，输出可限定起止月份；
- 每月按截止日当时有效的数据重放，不把后续月份的退款或更正倒算到上月；
- 差异按原单定位首次异常，按相对上月的变化区分当期新增、历史结转与已更正；
- 每月比较期初、发生额与期末：总账实际数对比独立依据推导的应有数，期初承接上月末；
- 清单只读，不修改任何业务数据与报表原值。
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

import models
from account_codes import (
    ACCOUNTS_PAYABLE,
    ACCOUNTS_RECEIVABLE,
    BANK_DEPOSITS,
    CASH_ON_HAND,
    INVENTORY_GOODS,
    RAW_MATERIALS,
)
from domain.ledger_sign import signed_by_side
from errors import BusinessError, ErrorCode
from source_ref import SourceRef
from models_finance import (
    AccountMove,
    AccountMoveLine,
    LedgerAccount,
    PurchaseReturn,
    SaleReturn,
)
from services.independent_reconciliation import reconcile
from services.reconciliation_format import (
    DIRECTION_LABELS,
    DIRECTION_OVERSTATED,
    DIRECTION_UNDERSTATED,
    ITEM_DIFFERENCE,
    ITEM_PENDING,
)
from services.reconciliation_types import (
    SECTION_KEYS,
    SECTION_LABELS,
    STATUS_DIFFERENCES,
    STATUS_NEEDS_REVIEW,
    STATUS_PASSED,
)
from services.observation_period import observation_brief
from services.reconciliation_manifest import (
    coverage_boundary,
    is_object_evidence_category,
)
from utils import Q2, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

CHECK_NAME = "history_replay"
CHECK_LABEL = "历史只读清单（按月份回放）"

REPLAY_SEGMENT_MONTHS = 60

LIFECYCLE_NEW = "new"
LIFECYCLE_CARRIED_OVER = "carried_over"
LIFECYCLE_CORRECTED = "corrected"
LIFECYCLE_UNREVIEWED = "unreviewed"
LIFECYCLE_LABELS = {
    LIFECYCLE_NEW: "当期新增",
    LIFECYCLE_CARRIED_OVER: "历史结转",
    LIFECYCLE_CORRECTED: "已更正",
    LIFECYCLE_UNREVIEWED: "未复核",
}

# 未复核原因分类：同项转待核 / 该项核对跳过 / 缺少同对象相符证据 / 证据冲突等
UNREVIEWED_KIND_PENDING = "pending"
UNREVIEWED_KIND_SKIPPED = "skipped"
UNREVIEWED_KIND_NO_EVIDENCE = "no_evidence"
UNREVIEWED_KIND_CONFLICT = "conflict"
UNREVIEWED_KIND_UNCOVERED = "uncovered"
UNREVIEWED_KIND_READ_FAILURE = "read_failure"

EVIDENCE_OUTCOME_MATCHED = "matched"

_ZERO = Decimal("0")

BALANCE_GROUPS = (
    {
        "key": "cash",
        "label": "库存现金",
        "codes": (CASH_ON_HAND,),
        "normal_credit": False,
        "category": "gl_cash_balance",
        "skip_object": "总账资金余额",
    },
    {
        "key": "bank",
        "label": "银行存款",
        "codes": (BANK_DEPOSITS,),
        "normal_credit": False,
        "category": "gl_bank_balance",
        "skip_object": "总账资金余额",
    },
    {
        "key": "inventory",
        "label": "存货",
        "codes": (RAW_MATERIALS, INVENTORY_GOODS),
        "normal_credit": False,
        "category": "inventory_gl_value",
        "skip_object": "总账存货余额",
    },
    {
        "key": "receivable",
        "label": "应收账款",
        "codes": (ACCOUNTS_RECEIVABLE,),
        "normal_credit": False,
        "category": "gl_receivable_balance",
        "skip_object": "应收账款总账核对",
    },
    {
        "key": "payable",
        "label": "应付账款",
        "codes": (ACCOUNTS_PAYABLE,),
        "normal_credit": True,
        "category": "gl_payable_balance",
        "skip_object": "应付账款总账核对",
    },
)
_BALANCE_CATEGORIES = frozenset(group["category"] for group in BALANCE_GROUPS)


def _money(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _fmt_money(value) -> Optional[str]:
    if value is None:
        return None
    return str(_money(value))


def _date_of(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _parse_month(value: str) -> tuple:
    if not isinstance(value, str) or len(value) != 7 or value[4] != "-":
        raise BusinessError(
            code=ErrorCode.HISTORY_REPLAY_INVALID,
            data={"details": "月份格式应为 YYYY-MM"},
        )
    year_text, month_text = value.split("-", 1)
    if not year_text.isdigit() or not month_text.isdigit():
        raise BusinessError(
            code=ErrorCode.HISTORY_REPLAY_INVALID,
            data={"details": "月份格式应为 YYYY-MM"},
        )
    year = int(year_text)
    month = int(month_text)
    if month < 1 or month > 12:
        raise BusinessError(
            code=ErrorCode.HISTORY_REPLAY_INVALID,
            data={"details": "月份格式应为 YYYY-MM"},
        )
    return year, month


def _month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _add_months(year: int, month: int, delta: int) -> tuple:
    total = year * 12 + (month - 1) + delta
    return total // 12, total % 12 + 1


def _month_bounds(year: int, month: int) -> tuple:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _month_range(start: tuple, end: tuple) -> list:
    months = []
    current = start
    while current <= end:
        months.append(current)
        current = _add_months(current[0], current[1], 1)
    return months


def _lifecycle_sets(current_keys, previous_keys) -> dict:
    current = set(current_keys)
    previous = set(previous_keys)
    return {
        "new": sorted(current - previous),
        "carried_over": sorted(current & previous),
        "corrected": sorted(previous - current),
    }


def _unreviewed_skip_reason(item: dict, skipped_rows: list) -> Optional[str]:
    """上期差异项当月是否因该项核对被跳过而「未复核」；返回跳过原因，无则 None。

    覆盖不足（coverage.skipped 带 categories 声明）时保留上期异常与最后证据，
    标「未复核」，不按已更正消除（#488）；同范围核对正常执行且差异消失才算已更正。
    """
    category = item.get("category")
    source_document = item.get("source_document") or {}
    source_id = source_document.get("id")
    source_kind = source_document.get("kind")
    for row in skipped_rows or []:
        if category not in (row.get("categories") or []):
            continue
        source_kinds = row.get("source_kinds")
        if source_kinds and source_kind and source_kind not in source_kinds:
            continue
        source_ids = row.get("source_ids")
        if source_ids and source_id not in source_ids:
            continue
        return row.get("reason") or "该项核对本次跳过，未复核"
    return None


def _pending_unreviewed_reason(pending_item: dict) -> str:
    """同对象本月转为待核时的原因：保留待核项自己写明的关键事实缺口。"""
    label = pending_item.get("root_cause_label")
    if label:
        return label
    basis = pending_item.get("basis")
    if basis:
        return basis
    return "同项核对本月转为待核，未复核"


def _source_refs(item: dict) -> list:
    """从已有来源信息构建可回查的来源引用；缺失或类型不在词汇表内不发假标识。"""
    refs = []
    seen = set()
    source_document = item.get("source_document") or {}
    candidates = [(source_document.get("kind"), source_document.get("id"))]
    for voucher in item.get("related_vouchers") or []:
        candidates.append((voucher.get("source_type"), voucher.get("source_id")))
    for source_type, source_id in candidates:
        ref = SourceRef.of(source_type, source_id)
        if ref is None:
            continue
        marker = (ref.source_type, ref.source_id)
        if marker in seen:
            continue
        seen.add(marker)
        refs.append(ref.to_dict())
    return refs


def _resolution_evidence(
    item: dict,
    month_key: str,
    result: dict,
    *,
    kind: str,
    conclusion: str,
) -> dict:
    """已核清依据：核对日期、对象、适用范围、独立来源与结论。"""
    source_document = item.get("source_document") or {}
    return {
        "checked_month": month_key,
        "as_of": result.get("as_of"),
        "scope": result.get("scope"),
        "object": {
            "key": item.get("key"),
            "section": item.get("section"),
            "category": item.get("category"),
            "source_kind": source_document.get("kind"),
            "source_id": source_document.get("id"),
        },
        "evidence_identity": "verified_path",
        "conclusion": conclusion,
        "basis": kind,
        "source_refs": _source_refs(item),
    }


_EVIDENCE_UNREVIEWED_REASONS = {
    "pending": "同项本次核对仍为待核，未复核",
    "uncovered": "本次核对该对象范围不完整，未复核",
    "conflict": "同一对象本次核对存在相互矛盾的结论，未复核",
    "read_failure": "本次核对该对象读取失败，未复核",
    "difference": "本次核对证据显示仍有差异但未列入差异清单，未复核",
}


def _same_evidence_identity(row: dict, item: dict, account_id: int,
                           ledger_id: Optional[int]) -> bool:
    source = item.get("source_document") or {}
    return (
        ledger_id is not None
        and type(row.get("account_id")) is int and row["account_id"] == account_id
        and type(row.get("ledger_id")) is int and row["ledger_id"] == ledger_id
        and row.get("section") == item.get("section")
        and row.get("category") == item.get("category")
        and row.get("source_kind") == source.get("kind")
        and str(row.get("source_id")) == str(source.get("id"))
        and (row.get("key_suffix") or "") == (item.get("key_suffix") or "")
    )


def _comparison_scope(item: dict, result: dict, as_of: str,
                      account_id: int, ledger_id: Optional[int]) -> Optional[str]:
    """只从本次真实同对象独立结果取得原比较范围；缺失不猜一个新范围。"""
    rows = [row for row in (result.get("object_results") or [])
            if row.get("key") == item.get("key")]
    if not rows or any(
            not _same_evidence_identity(row, item, account_id, ledger_id)
            or row.get("as_of") != as_of
            or row.get("evidence_identity") != "independent"
            or row.get("outcome") != "difference"
            or not isinstance(row.get("scope"), str) or not row["scope"].strip()
            for row in rows):
        return None
    scopes = {(row["scope"], row.get("expected"), row.get("actual")) for row in rows}
    return rows[0]["scope"] if len(scopes) == 1 else None


def _evaluate_object_evidence(item: dict, result: dict, month_end: str,
                              account_id: int, ledger_id: Optional[int]) -> tuple:
    """判断本次核对是否为旧项提供同对象、同截止日、独立且完整的相符证据。

    空结果、缺对象、同源自证、范围缺失、身份不符或结论冲突都不能解除旧错。
    返回 (unreviewed_kind, reason, matched_row)；matched_row 非空才允许解除。
    """
    key = item.get("key")
    rows = [
        row for row in (result.get("object_results") or [])
        if row.get("key") == key
    ]
    if not rows:
        return (
            UNREVIEWED_KIND_NO_EVIDENCE,
            "本次核对未提供该对象的相符证据，未复核",
            None,
        )
    if not all(_same_evidence_identity(row, item, account_id, ledger_id) for row in rows):
        return (UNREVIEWED_KIND_CONFLICT, "本次核对证据的账套、总账或对象身份与旧项不一致，未复核", None)
    if any(not isinstance(row.get("scope"), str) or not row["scope"].strip()
           for row in rows):
        return (UNREVIEWED_KIND_NO_EVIDENCE, "本次核对证据缺适用范围，未复核", None)
    conclusions = {
        (row.get("outcome"), row.get("expected"), row.get("actual"),
         row.get("scope"), row.get("evidence_identity"), row.get("as_of"))
        for row in rows
    }
    if len(conclusions) > 1:
        return (UNREVIEWED_KIND_CONFLICT, "同一对象本次核对存在多条相互矛盾的结论，未复核", None)
    row = rows[0]
    previous_scope = item.get("comparison_scope")
    if previous_scope is not None and row.get("scope") != previous_scope:
        return (UNREVIEWED_KIND_UNCOVERED, "本次核对范围与旧差异的范围不相同，未复核", None)
    if row.get("as_of") != month_end:
        return (
            UNREVIEWED_KIND_NO_EVIDENCE,
            "本次核对证据的截止日与本月不一致，未复核",
            None,
        )
    if not (row.get("scope") or "").strip():
        return (
            UNREVIEWED_KIND_NO_EVIDENCE,
            "本次核对证据缺少适用范围，未复核",
            None,
        )
    if row.get("evidence_identity") != "independent":
        return (
            UNREVIEWED_KIND_NO_EVIDENCE,
            "同源自证或非独立证据不能作为相符依据，未复核",
            None,
        )
    outcome = row.get("outcome")
    if outcome == EVIDENCE_OUTCOME_MATCHED:
        if previous_scope is None:
            return (
                UNREVIEWED_KIND_NO_EVIDENCE,
                "首次异常没有独立比较范围证明，不能把本期相符冒充原范围已核清",
                None,
            )
        if row.get("expected") is None or row.get("actual") is None:
            return (
                UNREVIEWED_KIND_NO_EVIDENCE,
                "相符证据缺少比较金额，未复核",
                None,
            )
        if str(row.get("expected")) != str(row.get("actual")):
            return (
                UNREVIEWED_KIND_CONFLICT,
                "相符证据的应有值与实际值不一致，未复核",
                None,
            )
        return ("matched", None, row)
    reason = row.get("reason") or _EVIDENCE_UNREVIEWED_REASONS.get(
        outcome, "本次核对未给出相符结论，未复核")
    kind = outcome if outcome in (
        UNREVIEWED_KIND_PENDING, UNREVIEWED_KIND_UNCOVERED,
        UNREVIEWED_KIND_CONFLICT, UNREVIEWED_KIND_READ_FAILURE,
    ) else UNREVIEWED_KIND_NO_EVIDENCE
    return (kind, reason, None)


def _resolution_evidence_from_object(item: dict, matched: dict, month_key: str) -> dict:
    """以同对象独立相符证据解除旧错时的依据。"""
    source_document = item.get("source_document") or {}
    return {
        "checked_month": month_key,
        "as_of": matched.get("as_of"),
        "scope": matched.get("scope"),
        "object": {
            "key": item.get("key"),
            "section": item.get("section"),
            "category": item.get("category"),
            "source_kind": source_document.get("kind"),
            "source_id": source_document.get("id"),
        },
        "evidence_identity": matched["evidence_identity"],
        "account_id": matched["account_id"],
        "ledger_id": matched["ledger_id"],
        "expected": matched.get("expected"),
        "actual": matched.get("actual"),
        "conclusion": matched.get("reason") or "同对象独立核对相符",
        "basis": "object_evidence",
        "source_refs": list(matched.get("source_refs") or []),
    }


def _matched_balance_evidence(
    result: dict, category: str, month_end: Optional[str],
    account_id: Optional[int] = None, ledger_id: Optional[int] = None,
) -> Optional[dict]:
    rows = [row for row in (result.get("object_results") or [])
            if row.get("category") == category
            and (month_end is None or row.get("as_of") == month_end)]
    if account_id is not None and any(
            type(row.get("account_id")) is not int or row["account_id"] != account_id
            or type(row.get("ledger_id")) is not int or row["ledger_id"] != ledger_id
            for row in rows):
        return None
    if not rows or any(
            row.get("outcome") != EVIDENCE_OUTCOME_MATCHED
            or row.get("evidence_identity") != "independent"
            or not isinstance(row.get("scope"), str) or not row["scope"].strip()
            or row.get("expected") is None or row.get("actual") is None
            or str(row["expected"]) != str(row["actual"])
            for row in rows):
        return None
    conclusions = {(str(row["expected"]), str(row["actual"]), row["scope"],
                    row.get("balance_scope")) for row in rows}
    return rows[0] if len(conclusions) == 1 else None


def _first_anomaly_date(item: dict) -> Optional[str]:
    earliest_date = item.get("earliest_date")
    if earliest_date is not None:
        return earliest_date
    source_document = item.get("source_document")
    if source_document is None:
        return None
    return source_document.get("date")


def _normal_net(group: dict, debit: Decimal, credit: Decimal) -> Decimal:
    side = "credit_net" if group["normal_credit"] else "net"
    return _money(signed_by_side(debit, credit, side))


def _closing_of(group: dict, totals: dict) -> Decimal:
    opening = _normal_net(group, totals["opening_debit"], totals["opening_credit"])
    movement = _normal_net(group, totals["debit"], totals["credit"])
    return _money(opening + movement)


def _balance_row(
    group: dict,
    totals: dict,
    expected_opening_info: dict,
    expected_closing_info: dict,
    previous_closing: Decimal,
) -> dict:
    opening = _normal_net(group, totals["opening_debit"], totals["opening_credit"])
    debit = _money(totals["debit"])
    credit = _money(totals["credit"])
    movement = _normal_net(group, totals["debit"], totals["credit"])
    closing = _money(opening + movement)
    checked = bool(
        expected_opening_info["checked"] and expected_closing_info["checked"]
    )
    opening_identity = expected_opening_info.get("evidence_identity") or "not_checked"
    closing_identity = expected_closing_info.get("evidence_identity") or "not_checked"
    combined_identity = (opening_identity if opening_identity == closing_identity else "mixed")
    if not checked:
        combined_identity = "not_checked"
    row = {
        "key": group["key"],
        "label": group["label"],
        "account_codes": list(group["codes"]),
        "opening": _fmt_money(opening),
        "debit": _fmt_money(debit),
        "credit": _fmt_money(credit),
        "movement": _fmt_money(movement),
        "closing": _fmt_money(closing),
        "expected_opening": None,
        "expected_movement": None,
        "expected_closing": None,
        "opening_difference": None,
        "movement_difference": None,
        "closing_difference": None,
        "has_difference": False,
        "difference_direction": None,
        "difference_direction_label": None,
        "checked": checked,
        "check_skipped_reason": None,
        "scope_gap": bool(expected_opening_info.get("scope_gap") or expected_closing_info.get("scope_gap")),
        "evidence_identity": combined_identity,
        "evidence_by_measure": {
            "opening": opening_identity,
            "closing": closing_identity,
            "movement": combined_identity,
        },
        "continuity": {
            "previous_closing": _fmt_money(previous_closing),
            "opening_equals_previous_closing": (
                abs(opening - previous_closing) <= MONEY_TOLERANCE
            ),
            "closing_equals_opening_plus_movement": (
                abs(closing - (opening + movement)) <= MONEY_TOLERANCE
            ),
            "evidence_identity": "self_evident",
        },
    }
    if not checked:
        reason = expected_opening_info.get("reason")
        if reason is None:
            reason = expected_closing_info.get("reason")
        row["check_skipped_reason"] = reason
        return row
    expected_opening = _money(expected_opening_info["expected"])
    expected_closing = _money(expected_closing_info["expected"])
    expected_movement = _money(expected_closing - expected_opening)
    opening_difference = _money(opening - expected_opening)
    movement_difference = _money(movement - expected_movement)
    closing_difference = _money(closing - expected_closing)
    row["expected_opening"] = _fmt_money(expected_opening)
    row["expected_movement"] = _fmt_money(expected_movement)
    row["expected_closing"] = _fmt_money(expected_closing)
    row["opening_difference"] = _fmt_money(opening_difference)
    row["movement_difference"] = _fmt_money(movement_difference)
    row["closing_difference"] = _fmt_money(closing_difference)
    candidates = (closing_difference, movement_difference, opening_difference)
    has_difference = any(
        abs(diff) > MONEY_TOLERANCE for diff in candidates
    )
    row["has_difference"] = has_difference
    if has_difference:
        for diff in candidates:
            if abs(diff) > MONEY_TOLERANCE:
                direction = (
                    DIRECTION_OVERSTATED if diff > _ZERO else DIRECTION_UNDERSTATED
                )
                row["difference_direction"] = direction
                row["difference_direction_label"] = DIRECTION_LABELS[direction]
                break
    return row


def _skipped_reason(result: dict, object_name: str) -> Optional[str]:
    coverage = result.get("coverage")
    if coverage is None:
        return None
    skipped = coverage.get("skipped")
    if skipped is None:
        return None
    for row in skipped:
        if row.get("object") == object_name:
            return row.get("reason")
    return None


def _expected_balances(
    result: dict, gl_closing: dict, *, month_end: Optional[str] = None,
    account_id: Optional[int] = None, ledger_id: Optional[int] = None,
) -> dict:
    """从独立核对结果取各科目组的应有期末；核对被跳过时标未核，不补零。

    已接入独立应有数的科目组（总账存货）必须读到同对象独立相符证据；
    尚未接通的科目组保留原展示语义，但明确标同源自证，不计入独立验证。
    """
    items_by_category = {}
    for item in result.get("items", []):
        category = item.get("category")
        if category in _BALANCE_CATEGORIES:
            items_by_category[category] = item
    expected = {}
    for group in BALANCE_GROUPS:
        category = group["category"]
        item = items_by_category.get(category)
        if category in ("gl_payable_balance", "gl_bank_balance"):
            partial_scope = "purchase_sources_only" if category == "gl_payable_balance" else "known_bank_sources_only"
            scope_reason = ("当前独立核对的是采购来源，不覆盖费用、资产或其他来源；全2202待核，保留采购子范围差异"
                            if category == "gl_payable_balance" else "仅核已验证银行来源，原件费用或其他来源不完整；全1002待核，保留已核范围差异")
            scope_rows = [
                row for row in (result.get("object_results") or [])
                if row.get("category") == category
                and (account_id is None or (row.get("account_id") == account_id
                                           and row.get("ledger_id") == ledger_id))
                and (month_end is None or row.get("as_of") == month_end)
            ]
            if ((item is not None and item.get("balance_scope") == partial_scope)
                    or any(row.get("balance_scope") == partial_scope for row in scope_rows)):
                expected[group["key"]] = {
                    "checked": False, "expected": None,
                    "reason": scope_reason,
                    "evidence_identity": "not_checked",
                    "scope_gap": True,
                }
                continue
        if item is not None:
            expected_value = item.get("expected_value")
            identity = item.get("evidence_identity")
            if expected_value is None or identity != "independent":
                expected[group["key"]] = {
                    "checked": False,
                    "expected": None,
                    "reason": ("差异项缺少应有值，无法比较" if expected_value is None
                               else "差异项缺独立证据，不确认为全科目独立应有值"),
                    "evidence_identity": "not_checked",
                }
            else:
                expected[group["key"]] = {
                    "checked": True,
                    "expected": to_decimal(expected_value),
                    "reason": None,
                    "evidence_identity": identity,
                }
            continue
        reason = _skipped_reason(result, group["skip_object"])
        if reason is not None:
            expected[group["key"]] = {
                "checked": False,
                "expected": None,
                "reason": reason,
                "evidence_identity": "not_checked",
            }
            continue
        if is_object_evidence_category(category):
            matched = _matched_balance_evidence(result, category, month_end, account_id, ledger_id)
            if matched is None:
                expected[group["key"]] = {
                    "checked": False,
                    "expected": None,
                    "reason": "本次核对未提供该科目组的独立相符证据",
                    "evidence_identity": "not_checked",
                }
            else:
                expected[group["key"]] = {
                    "checked": True,
                    "expected": to_decimal(matched["expected"]),
                    "reason": None,
                    "evidence_identity": matched["evidence_identity"],
                }
            continue
        expected[group["key"]] = {
            "checked": True,
            "expected": gl_closing[group["key"]],
            "reason": None,
            "evidence_identity": "self_evident",
        }
    return expected


def _account_ledger(db: Session, account_id: int) -> tuple:
    account = db.query(models.Account).filter(
        models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)
    from services.general_ledger_identity import get_existing_ledger
    ledger = get_existing_ledger(db, account.id)
    return account, ledger


def _business_day_bounds(
    db: Session, account_id: int, ledger_id: Optional[int]
) -> tuple:
    days = []

    def add_dates(query, column) -> None:
        for (value,) in query.with_entities(column).all():
            day = _date_of(value)
            if day is not None:
                days.append(day)

    add_dates(
        db.query(models.OpeningBalance).filter(
            models.OpeningBalance.account_id == account_id),
        models.OpeningBalance.date_l1,
    )
    add_dates(
        db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == account_id),
        models.BankTransaction.transaction_date_l1,
    )
    add_dates(
        db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.account_id == account_id),
        models.CashFlowTransaction.transaction_date_l1,
    )
    add_dates(
        db.query(models.Receipt).filter(models.Receipt.account_id == account_id),
        models.Receipt.receipt_date_l1,
    )
    add_dates(
        db.query(models.Payment).filter(models.Payment.account_id == account_id),
        models.Payment.payment_date_l1,
    )
    add_dates(
        db.query(models.SaleOrder).filter(models.SaleOrder.account_id == account_id),
        models.SaleOrder.sale_date_l1,
    )
    add_dates(
        db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.account_id == account_id),
        models.PurchaseOrder.purchase_date_l1,
    )
    add_dates(
        db.query(models.StockMove).filter(models.StockMove.account_id == account_id),
        models.StockMove.move_date_l1,
    )
    add_dates(
        db.query(models.ReturnAllocation).filter(
            models.ReturnAllocation.account_id == account_id),
        models.ReturnAllocation.return_date,
    )
    add_dates(
        db.query(models.Invoice).filter(models.Invoice.account_id == account_id),
        models.Invoice.issue_date_l1,
    )
    if ledger_id is not None:
        add_dates(
            db.query(AccountMove).filter(
                AccountMove.ledger_id == ledger_id,
                AccountMove.state == "posted",
            ),
            AccountMove.date_l1,
        )
        add_dates(
            db.query(SaleReturn).filter(SaleReturn.ledger_id == ledger_id),
            SaleReturn.return_date_l1,
        )
        add_dates(
            db.query(PurchaseReturn).filter(PurchaseReturn.ledger_id == ledger_id),
            PurchaseReturn.return_date_l1,
        )
    if not days:
        return None, None
    return min(days), max(days)


def _gl_posted_rows(db: Session, ledger_id: Optional[int], end_date: date) -> list:
    if ledger_id is None:
        return []
    rows = db.query(
        AccountMove.date_l1,
        LedgerAccount.code,
        AccountMoveLine.debit_l2,
        AccountMoveLine.credit_l2,
    ).join(
        AccountMoveLine, AccountMoveLine.move_id == AccountMove.id
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
    ).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.state == "posted",
        AccountMove.date_l1 <= end_date,
        LedgerAccount.ledger_id == ledger_id,
    ).all()
    result = []
    for day_value, code, debit, credit in rows:
        day = _date_of(day_value)
        if day is None or code is None:
            continue
        result.append((day, code, to_decimal(debit), to_decimal(credit)))
    return result


def _group_rows(gl_rows: list, group: dict) -> list:
    prefixes = group["codes"]
    matched = [
        (day, debit, credit)
        for day, code, debit, credit in gl_rows
        if any(code == prefix or code.startswith(prefix) for prefix in prefixes)
    ]
    matched.sort(key=lambda row: row[0])
    return matched


def _month_totals(gl_rows: list, groups: tuple, bounds_list: list) -> tuple:
    """按月汇总各科目组期初/发生额借贷；返回 (每月汇总, 基线期末余额)。"""
    group_series = []
    baseline = {}
    first_start = bounds_list[0][0]
    for group in groups:
        rows = _group_rows(gl_rows, group)
        index = 0
        opening_debit = _ZERO
        opening_credit = _ZERO
        while index < len(rows) and rows[index][0] < first_start:
            opening_debit += rows[index][1]
            opening_credit += rows[index][2]
            index += 1
        baseline[group["key"]] = _normal_net(group, opening_debit, opening_credit)
        monthly = []
        for _month_start, month_end in bounds_list:
            month_debit = _ZERO
            month_credit = _ZERO
            while index < len(rows) and rows[index][0] <= month_end:
                month_debit += rows[index][1]
                month_credit += rows[index][2]
                index += 1
            monthly.append({
                "opening_debit": opening_debit,
                "opening_credit": opening_credit,
                "debit": month_debit,
                "credit": month_credit,
            })
            opening_debit += month_debit
            opening_credit += month_credit
        group_series.append(monthly)
    per_month = []
    for month_index in range(len(bounds_list)):
        per_month.append({
            group["key"]: group_series[group_index][month_index]
            for group_index, group in enumerate(groups)
        })
    return per_month, baseline


def _merge_anomaly(
    store: dict,
    item: dict,
    month_key: str,
    lifecycle: str,
    anomaly_meta: dict,
) -> None:
    key = item["key"]
    round_no = item.get("round", 1)
    meta = anomaly_meta.get((key, round_no)) or {}
    store_key = (key, round_no)
    if store_key not in store:
        first_item = meta.get("first_item") or item
        first_month = meta.get("first_anomaly_month")
        source_document = first_item.get("source_document")
        if source_document is None:
            source_document = {}
        section = first_item.get("section")
        store[store_key] = {
            "key": key,
            "round": round_no,
            "section": section,
            "section_label": SECTION_LABELS.get(section, section),
            "category": first_item.get("category"),
            "category_label": first_item.get("category_label"),
            "root_cause": first_item.get("root_cause"),
            "root_cause_label": first_item.get("root_cause_label"),
            "source_document": source_document,
            "first_anomaly_month": first_month,
            "first_anomaly_date": _first_anomaly_date(first_item),
            "first_anomaly": {
                "expected_value": first_item.get("expected_value"),
                "actual_value": first_item.get("actual_value"),
                "actual_display": first_item.get("actual_display"),
                "missing_actual": first_item.get("missing_actual"),
                "difference_amount": first_item.get("difference_amount"),
                "difference_direction": first_item.get("difference_direction"),
                "difference_direction_label": first_item.get("difference_direction_label"),
                "earliest_date": first_item.get("earliest_date"),
                "basis": first_item.get("basis"),
                "related_transactions": list(first_item.get("related_transactions", [])),
                "related_vouchers": list(first_item.get("related_vouchers", [])),
                "handling_entry": first_item.get("handling_entry"),
            },
            "status": "active",
            "corrected_in_month": None,
            "months": [],
            "evidence_identity": first_item.get("evidence_identity"),
        }
    anomaly = store[store_key]
    anomaly.update({
        "lifecycle": lifecycle,
        "lifecycle_label": LIFECYCLE_LABELS.get(lifecycle, lifecycle),
        "last_confirmed_month": item.get("last_confirmed_month"),
        "last_confirmed_amount": item.get("last_confirmed_amount"),
        "current_difference_amount": item.get("current_difference_amount"),
        "last_seen_month": item.get("last_seen_month"),
        "unreviewed_reason": item.get("unreviewed_reason"),
        "unreviewed_kind": item.get("unreviewed_kind"),
        "resolution_evidence": item.get("resolution_evidence"),
    })
    anomaly["months"].append({
        "month": month_key,
        "lifecycle": lifecycle,
        "lifecycle_label": LIFECYCLE_LABELS.get(lifecycle, lifecycle),
        "difference_amount": item.get("difference_amount"),
        "difference_direction": item.get("difference_direction"),
        "last_confirmed_month": item.get("last_confirmed_month"),
        "last_confirmed_amount": item.get("last_confirmed_amount"),
        "current_difference_amount": item.get("current_difference_amount"),
        "last_seen_month": item.get("last_seen_month"),
        "unreviewed_reason": item.get("unreviewed_reason"),
        "resolution_evidence": item.get("resolution_evidence"),
    })


def replay_history(
    db: Session,
    account_id: int,
    *,
    start_month: Optional[str] = None,
    end_month: Optional[str] = None,
    cutoff_date: Optional[date] = None,
) -> dict[str, Any]:
    """按月份回放历史账本，输出只读差异清单与每月期初/发生额/期末比较。

    cutoff_date 给出时，最后一个月的核对截止日取该日期（不晚于当月末），
    日报与更正后复核不能借用截止日之后的更正或凭证。
    """
    account, ledger = _account_ledger(db, account_id)
    ledger_id = ledger.id if ledger is not None else None
    earliest_day, latest_day = _business_day_bounds(db, account_id, ledger_id)
    today = date.today()
    if cutoff_date is not None:
        if earliest_day is not None and earliest_day > cutoff_date:
            earliest_day = None
            latest_day = None
        elif latest_day is not None and latest_day > cutoff_date:
            latest_day = cutoff_date

    if start_month is not None:
        start = _parse_month(start_month)
    elif earliest_day is not None:
        start = (earliest_day.year, earliest_day.month)
    else:
        start = (today.year, today.month)
    if end_month is not None:
        end = _parse_month(end_month)
    elif latest_day is not None:
        end = (latest_day.year, latest_day.month)
    else:
        end = (today.year, today.month)
    if cutoff_date is not None and end > (cutoff_date.year, cutoff_date.month):
        end = (cutoff_date.year, cutoff_date.month)
    if start > end:
        raise BusinessError(
            code=ErrorCode.HISTORY_REPLAY_INVALID,
            data={"details": "开始月份不能晚于结束月份"},
        )

    earliest_month = (
        (earliest_day.year, earliest_day.month)
        if earliest_day is not None else start
    )
    internal_start = min(start, earliest_month)
    internal_range = _month_range(internal_start, end)
    output_start_key = _month_key(start[0], start[1])
    ledger_view = {
        "account_id": account.id,
        "account_name": account.name,
        "account_code": account.code,
    }

    gl_end = _month_bounds(*internal_range[-1])[1]
    if cutoff_date is not None and cutoff_date < gl_end:
        gl_end = cutoff_date
    gl_rows = _gl_posted_rows(db, ledger_id, gl_end)
    prev_expected = None
    prev_items_by_key = None
    prev_closing = None
    anomaly_meta: dict = {}
    current_round: dict = {}
    pending_first_seen: dict = {}
    all_records = []
    bounds_list = []
    per_month_totals = []

    # 按月分段计算（每段最多 REPLAY_SEGMENT_MONTHS 个月），段间承接上月末差异与余额基线，
    # 结果与连续回放一致；单月月结不受账本总跨度限制（#492）。
    for position, (year, month) in enumerate(internal_range):
        index = position % REPLAY_SEGMENT_MONTHS
        if index == 0:
            segment_range = internal_range[position:position + REPLAY_SEGMENT_MONTHS]
            bounds_list = [_month_bounds(y, m) for y, m in segment_range]
            per_month_totals, baseline_gl = _month_totals(
                gl_rows, BALANCE_GROUPS, bounds_list)
            if prev_items_by_key is None:
                baseline_day = bounds_list[0][0] - timedelta(days=1)
                baseline_result = reconcile(db, account_id, as_of=baseline_day)
                prev_expected = _expected_balances(
                    baseline_result, baseline_gl,
                    month_end=baseline_day.isoformat(), account_id=account_id, ledger_id=ledger_id,
                )
                prev_items_by_key = {
                    item["key"]: {
                        **item, "comparison_scope": _comparison_scope(
                            item, baseline_result, baseline_day.isoformat(), account_id, ledger_id)}
                    for item in baseline_result["items"] if item["status"] == ITEM_DIFFERENCE
                }
                prev_closing = baseline_gl
        month_key = _month_key(year, month)
        month_start, month_end = bounds_list[index]
        if (cutoff_date is not None and (year, month) == end
                and month_end > cutoff_date):
            month_end = cutoff_date
        result = reconcile(db, account_id, as_of=month_end)
        all_items = result["items"]
        diff_items = [
            item for item in all_items if item["status"] == ITEM_DIFFERENCE
        ]
        pending_items = [
            item for item in all_items if item["status"] == ITEM_PENDING
        ]
        current_by_key = {item["key"]: item for item in diff_items}
        pending_by_key: dict = {}
        for item in pending_items:
            pending_by_key.setdefault(item["key"], item)
        sets = _lifecycle_sets(current_by_key.keys(), prev_items_by_key.keys())
        skipped_rows = result.get("coverage", {}).get("skipped", [])
        unreviewed_reasons: dict = {}
        corrected_keys = []
        corrected_evidence: dict = {}
        month_end_text = month_end.isoformat()
        checked_categories = set(
            (result.get("coverage") or {}).get("checked_categories") or [])
        for key in sets["corrected"]:
            if key in pending_by_key:
                unreviewed_reasons[key] = (
                    UNREVIEWED_KIND_PENDING,
                    _pending_unreviewed_reason(pending_by_key[key]),
                )
                continue
            previous_item = prev_items_by_key[key]
            reason = _unreviewed_skip_reason(previous_item, skipped_rows)
            if reason is not None:
                unreviewed_reasons[key] = (UNREVIEWED_KIND_SKIPPED, reason)
                continue
            category = previous_item.get("category")
            if is_object_evidence_category(category):
                kind, evidence_reason, matched = _evaluate_object_evidence(
                    previous_item, result, month_end_text, account_id, ledger_id)
                if matched is None:
                    unreviewed_reasons[key] = (kind, evidence_reason)
                    continue
                corrected_keys.append(key)
                corrected_evidence[key] = _resolution_evidence_from_object(
                    previous_item, matched, month_key)
            else:
                if category not in checked_categories:
                    unreviewed_reasons[key] = (
                        UNREVIEWED_KIND_NO_EVIDENCE,
                        "本次核对未声明该类别已执行，未复核",
                    )
                    continue
                corrected_keys.append(key)
                corrected_evidence[key] = {
                    **_resolution_evidence(
                        previous_item, month_key, result,
                        kind="existing_verifiable_path",
                        conclusion="该类别既有核对路径正常执行，差异未再出现",
                    ),
                    "coverage_boundary": "verified_path",
                }

        for key in sets["new"]:
            state = current_round.get(key)
            if state is None:
                round_no = 1
            elif state.get("closed"):
                # 解除后再次出现：开启新一轮，保留前一轮的解除记录
                round_no = state.get("round", 1) + 1
            else:
                round_no = state.get("round", 1)
            current_round[key] = {"round": round_no, "closed": False}
            anomaly_meta.setdefault((key, round_no), {
                "first_anomaly_month": month_key,
                "first_item": current_by_key[key],
            })
        for key in sets["carried_over"]:
            if key not in current_round:
                current_round[key] = {"round": 1, "closed": False}
                anomaly_meta.setdefault((key, 1), {
                    "first_anomaly_month": None,
                    "first_item": prev_items_by_key[key],
                })
        for key in sets["corrected"]:
            if key not in current_round:
                current_round[key] = {"round": 1, "closed": False}
                anomaly_meta.setdefault((key, 1), {
                    "first_anomaly_month": None,
                    "first_item": prev_items_by_key[key],
                })

        month_active_items = []
        for item in diff_items:
            key = item["key"]
            lifecycle = (
                LIFECYCLE_NEW if key in sets["new"] else LIFECYCLE_CARRIED_OVER
            )
            round_no = current_round[key]["round"]
            meta = anomaly_meta[(key, round_no)]
            previous_item = prev_items_by_key.get(key)
            previous_amount = None
            if previous_item is not None:
                previous_amount = previous_item.get("difference_amount")
            entry = dict(item)
            entry["comparison_scope"] = (
                previous_item.get("comparison_scope") if previous_item is not None
                else _comparison_scope(item, result, month_end_text, account_id, ledger_id))
            entry["lifecycle"] = lifecycle
            entry["lifecycle_label"] = LIFECYCLE_LABELS[lifecycle]
            entry["round"] = round_no
            entry["first_anomaly_month"] = meta["first_anomaly_month"]
            entry["first_anomaly_date"] = _first_anomaly_date(meta["first_item"])
            entry["previous_difference_amount"] = (
                previous_amount if lifecycle == LIFECYCLE_CARRIED_OVER else None
            )
            entry["difference_changed"] = bool(
                lifecycle == LIFECYCLE_CARRIED_OVER
                and previous_item is not None
                and previous_amount != item.get("difference_amount")
            )
            entry["last_confirmed_month"] = month_key
            entry["last_confirmed_amount"] = item.get("difference_amount")
            entry["current_difference_amount"] = item.get("difference_amount")
            entry["last_seen_month"] = month_key
            entry["unreviewed_reason"] = None
            entry["unreviewed_kind"] = None
            entry["resolution_evidence"] = None
            month_active_items.append(entry)

        previous_month_key = _month_key(*_add_months(year, month, -1))
        for key, (unreviewed_kind, reason) in unreviewed_reasons.items():
            previous_item = prev_items_by_key[key]
            round_no = current_round[key]["round"]
            meta = anomaly_meta[(key, round_no)]
            entry = dict(previous_item)
            entry["lifecycle"] = LIFECYCLE_UNREVIEWED
            entry["lifecycle_label"] = LIFECYCLE_LABELS[LIFECYCLE_UNREVIEWED]
            entry["round"] = round_no
            entry["first_anomaly_month"] = meta["first_anomaly_month"]
            entry["first_anomaly_date"] = _first_anomaly_date(meta["first_item"])
            entry["previous_difference_amount"] = previous_item.get("difference_amount")
            entry["difference_changed"] = False
            entry["last_confirmed_month"] = (
                previous_item.get("last_confirmed_month") or previous_month_key
            )
            entry["last_confirmed_amount"] = (
                previous_item.get("last_confirmed_amount")
                if previous_item.get("last_confirmed_amount") is not None
                else previous_item.get("difference_amount")
            )
            entry["current_difference_amount"] = None
            entry["last_seen_month"] = month_key
            entry["unreviewed_reason"] = reason
            entry["unreviewed_kind"] = unreviewed_kind
            entry["resolution_evidence"] = None
            month_active_items.append(entry)

        month_corrected_items = []
        for key in corrected_keys:
            previous_item = prev_items_by_key[key]
            round_no = current_round[key]["round"]
            meta = anomaly_meta[(key, round_no)]
            entry = dict(previous_item)
            entry["lifecycle"] = LIFECYCLE_CORRECTED
            entry["lifecycle_label"] = LIFECYCLE_LABELS[LIFECYCLE_CORRECTED]
            entry["round"] = round_no
            entry["first_anomaly_month"] = meta["first_anomaly_month"]
            entry["first_anomaly_date"] = _first_anomaly_date(meta["first_item"])
            entry["last_confirmed_month"] = (
                previous_item.get("last_confirmed_month") or previous_month_key
            )
            entry["last_confirmed_amount"] = (
                previous_item.get("last_confirmed_amount")
                if previous_item.get("last_confirmed_amount") is not None
                else previous_item.get("difference_amount")
            )
            entry["current_difference_amount"] = None
            entry["last_seen_month"] = previous_month_key
            entry["corrected_in_month"] = month_key
            entry["unreviewed_reason"] = None
            entry["unreviewed_kind"] = None
            entry["resolution_evidence"] = corrected_evidence[key]
            month_corrected_items.append(entry)
            current_round[key]["closed"] = True

        month_pending_items = []
        for item in pending_items:
            key = item["key"]
            if key not in pending_first_seen:
                pending_first_seen[key] = month_key
            entry = dict(item)
            entry["first_seen_month"] = pending_first_seen[key]
            month_pending_items.append(entry)

        gl_closing = {
            group["key"]: _closing_of(group, per_month_totals[index][group["key"]])
            for group in BALANCE_GROUPS
        }
        expected_close = _expected_balances(
            result, gl_closing, month_end=month_end_text,
            account_id=account_id, ledger_id=ledger_id)
        balance_rows = [
            _balance_row(
                group,
                per_month_totals[index][group["key"]],
                prev_expected[group["key"]],
                expected_close[group["key"]],
                prev_closing[group["key"]],
            )
            for group in BALANCE_GROUPS
        ]
        balance_differences = sum(
            1 for row in balance_rows if row["has_difference"]
        )
        active_count = len(month_active_items)
        pending_count = len(month_pending_items)
        scope_gaps = sum(1 for row in balance_rows if row["scope_gap"])
        if active_count > 0 or balance_differences > 0:
            month_status = STATUS_DIFFERENCES
        elif pending_count > 0 or scope_gaps > 0:
            month_status = STATUS_NEEDS_REVIEW
        else:
            month_status = STATUS_PASSED

        all_records.append({
            "month": month_key,
            "period": {
                "start": month_start.isoformat(),
                "end": month_end.isoformat(),
            },
            "status": month_status,
            "summary": {
                "new": len(sets["new"]),
                "carried_over": len(sets["carried_over"]),
                "corrected": len(corrected_keys),
                "unreviewed": len(unreviewed_reasons),
                "active_differences": active_count,
                "balance_differences": balance_differences,
                "balance_scope_gaps": scope_gaps,
                "pending": pending_count,
            },
            "balances": balance_rows,
            "items": month_active_items,
            "corrected_items": month_corrected_items,
            "pending_items": month_pending_items,
            "coverage": {
                "sections": result["coverage"]["sections"],
                "skipped": result["coverage"]["skipped"],
            },
        })

        # 本月未结项（新发现 + 继续存在 + 未复核）全部结转下月；
        # 未复核项必须带着旧证据继续走，不能因为本月没测到就当作已消除。
        prev_items_by_key = {
            entry["key"]: entry for entry in month_active_items
        }
        prev_expected = expected_close
        prev_closing = gl_closing

    output_records = [
        record for record in all_records if record["month"] >= output_start_key
    ]

    anomalies_by_key: dict = {}
    for record in output_records:
        for item in record["items"]:
            _merge_anomaly(
                anomalies_by_key, item, record["month"], item["lifecycle"], anomaly_meta)
        for item in record["corrected_items"]:
            _merge_anomaly(
                anomalies_by_key, item, record["month"], LIFECYCLE_CORRECTED, anomaly_meta)
    anomalies = list(anomalies_by_key.values())
    for anomaly in anomalies:
        last_row = anomaly["months"][-1]
        if last_row["lifecycle"] == LIFECYCLE_CORRECTED:
            anomaly["status"] = "corrected"
            anomaly["corrected_in_month"] = last_row["month"]
        else:
            anomaly["status"] = "active"
            anomaly["corrected_in_month"] = None

    by_section = {}
    for section_key in SECTION_KEYS:
        section_anomalies = [
            anomaly for anomaly in anomalies if anomaly["section"] == section_key
        ]
        by_section[section_key] = {
            "label": SECTION_LABELS[section_key],
            "anomalies": len(section_anomalies),
            "active": sum(
                1 for anomaly in section_anomalies
                if anomaly["status"] == "active"
            ),
            "corrected": sum(
                1 for anomaly in section_anomalies
                if anomaly["status"] == "corrected"
            ),
        }
    by_direction = {DIRECTION_OVERSTATED: 0, DIRECTION_UNDERSTATED: 0}
    for anomaly in anomalies:
        direction = anomaly["first_anomaly"].get("difference_direction")
        if direction in by_direction:
            by_direction[direction] += 1

    if anomalies or any(
        record["status"] == STATUS_DIFFERENCES for record in output_records
    ):
        overall_status = STATUS_DIFFERENCES
    elif any(
        record["status"] == STATUS_NEEDS_REVIEW for record in output_records
    ):
        overall_status = STATUS_NEEDS_REVIEW
    else:
        overall_status = STATUS_PASSED

    summary = {
        "months": len(output_records),
        "months_with_differences": sum(
            1 for record in output_records
            if record["status"] == STATUS_DIFFERENCES
        ),
        "months_with_pending": sum(
            1 for record in output_records
            if record["summary"]["pending"] > 0
        ),
        "months_with_balance_scope_gaps": sum(
            1 for record in output_records if record["summary"]["balance_scope_gaps"] > 0),
        "new": sum(record["summary"]["new"] for record in output_records),
        "carried_over": sum(
            record["summary"]["carried_over"] for record in output_records),
        "corrected": sum(
            record["summary"]["corrected"] for record in output_records),
        "unreviewed": sum(
            record["summary"]["unreviewed"] for record in output_records),
        "anomalies": len(anomalies),
        "active_anomalies": sum(
            1 for anomaly in anomalies if anomaly["status"] == "active"),
        "corrected_anomalies": sum(
            1 for anomaly in anomalies if anomaly["status"] == "corrected"),
        "by_section": by_section,
        "by_direction": by_direction,
    }

    period = {
        "start_month": output_records[0]["month"] if output_records else None,
        "end_month": output_records[-1]["month"] if output_records else None,
        "months": [record["month"] for record in output_records],
        "replayed_from_month": all_records[0]["month"] if all_records else None,
        "replayed_through_month": all_records[-1]["month"] if all_records else None,
    }

    return {
        "check": CHECK_NAME,
        "check_label": CHECK_LABEL,
        "read_only": True,
        "writes": [],
        **observation_brief(),
        "status": overall_status,
        "ledger": ledger_view,
        "period": period,
        "scope": (
            "按月份回放历史账本：每月以当月末为截止日重放跨单据独立核对，"
            "按原单定位首次异常并区分当期新增、历史结转、已更正与未复核；"
            "还原当时有效的记录，不把后续月份的退款或更正倒算到上月；"
            "每月比较期初、发生额与期末；清单只读，不改业务数据与报表原值。"
        ),
        "summary": summary,
        "months": output_records,
        "anomalies": anomalies,
        "release_policy": coverage_boundary(),
        "coverage": {
            "months_scanned": len(all_records),
            "months_output": len(output_records),
            "note": (
                "从最早业务月份起逐月重放，输出可限定起止月份；"
                "每月期初承接上月末，期末 = 期初 + 发生额；"
                "总账实际数对比独立依据推导的应有数，期初与发生额差异同样列出；"
                "期初承接与期末加总校验同源，标 self_evident，不计入独立验证；"
                "已接入逐对象证据的类别（含采购范围应付、应收）须同账套、同总账、同范围、同截止日独立相符才解除。"
                "尚未接入的旧核对路径只标 verified_path，不作为独立相符证据；"
                "空结果、同源自证、范围不全与冲突证据在逐对象范围保留未复核。"
                "全2202其他来源未覆盖时单列待核，不拿采购子范围估算冒充全科目。 "
            ),
        },
        "ai_instruction": (
            "观察期（试运行）只报告，不显示全量通过；清单只读，不自动修改业务数据。"
            "status=passed 只表示本次回放范围各月相符；"
            "differences_found 表示历史月份存在已证实差异、本月存在更正影响或存在未复核事项；"
            "needs_review 表示只有待核事项。按 anomalies 的原单入口定位首次异常，"
            "lifecycle=new 为当期新增、carried_over 为历史结转、corrected 为已更正、"
            "unreviewed 为未复核（本期核对覆盖不足，保留上期异常不消除）；"
            "已更正的差异只在后续月份消失，不回改此前月份；真实更正走正式业务接口。"
        ),
    }
