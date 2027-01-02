"""Read-only business reconciliation and history evidence for both month-end
gate and report views. No dependency on transaction or preview composition.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date as date_cls, datetime
from decimal import Decimal
from typing import Any, Optional, TypedDict
from enums import BUSINESS_RECONCILIATION_STATE_LABELS, BusinessReconciliationState, ReconciliationItemStatus
from errors import BusinessError
from services.independent_reconciliation import reconcile
from services.observation_period import CONDITION_LABELS, CONDITION_UNEXPLAINED_DIFFERENCE, OBSERVATION_LABEL, OBSERVATION_STATE, classify_item_condition, collect_current_balance_history_errors, history_errors_note


BUSINESS_STATE_VERIFIED_IN_SCOPE = BusinessReconciliationState.VERIFIED_IN_SCOPE
BUSINESS_STATE_DIFFERENCES = BusinessReconciliationState.DIFFERENCES
BUSINESS_STATE_NEEDS_REVIEW = BusinessReconciliationState.NEEDS_REVIEW
BUSINESS_STATE_NOT_RUN = BusinessReconciliationState.NOT_RUN
BUSINESS_STATE_LABELS = BUSINESS_RECONCILIATION_STATE_LABELS


def _enrich_confirmed(item: dict) -> dict:
    condition = classify_item_condition(item) or CONDITION_UNEXPLAINED_DIFFERENCE
    enriched = dict(item)
    enriched["blocking_condition"] = condition
    enriched["blocking_condition_label"] = CONDITION_LABELS[condition]
    return enriched

def _enrich_history(rows: Optional[list]) -> list:
    enriched_rows = []
    for row in rows or []:
        enriched = dict(row)
        if not enriched.get("blocking_condition"):
            condition = classify_item_condition(
                {**enriched, "status": ReconciliationItemStatus.DIFFERENCE}
            ) or CONDITION_UNEXPLAINED_DIFFERENCE
            enriched["blocking_condition"] = condition
            enriched["blocking_condition_label"] = CONDITION_LABELS[condition]
        enriched_rows.append(enriched)
    return enriched_rows

def business_check_view(reconcile_result: Optional[dict], *,
                        error: Optional[str] = None,
                        history_errors: Optional[list] = None,
                        history_error: Optional[str] = None,
                        release_policy: Optional[dict] = None,
                        history_resolved: Optional[list] = None) -> dict:
    """业务核对行：四态展示，有差异与待核可同时存在，带出覆盖范围与跳过原因。

    观察期（试运行）只报告、不显示全量通过；已证实账务错误（confirmed_errors）与
    分类待确认（pending_classification）分开显示；影响当前余额的历史错误持续显示。
    """
    if reconcile_result is None:
        reason = error or "业务核对未运行"
        return {
            "key": "business_reconciliation",
            "label": "业务核对",
            "state": BUSINESS_STATE_NOT_RUN,
            "state_label": BUSINESS_STATE_LABELS[BUSINESS_STATE_NOT_RUN],
            "states": [BUSINESS_STATE_NOT_RUN],
            "state_labels": [BUSINESS_STATE_LABELS[BUSINESS_STATE_NOT_RUN]],
            "has_differences": False,
            "has_pending": False,
            "run": False,
            "trial_run": True,
            "observation_state": OBSERVATION_STATE,
            "observation_label": OBSERVATION_LABEL,
            "full_pass": False,
            "summary": {
                "total": None,
                "differences": None,
                "pending": None,
                "by_section": {},
                "by_direction": {},
            },
            "coverage": {
                "sections": [],
                "skipped": [],
                "note": "业务核对未运行，没有已核范围结论。",
            },
            "verification": {
                "independent_items": None,
                "self_evident_items": None,
                "unclassified_items": None,
                "self_evident_counted_as_independent": False,
                "note": "业务核对未运行，不产生独立验证计数。",
            },
            "items": [],
            "confirmed_errors": [],
            "pending_classification": [],
            "confirmed_error_count": None,
            "pending_classification_count": None,
            "history_errors": [],
            "history_error": None,
            "history_error_count": None,
            "history_note": None,
            "history_resolved": [],
            "history_resolved_count": None,
            "release_policy": release_policy,
            "status": None,
            "reason": reason,
            "note": reason,
            "ai_instruction": (
                "业务核对未运行，不能读作本次已核范围相符；"
                "请先排查读取失败原因后重新核对。"
            ),
        }

    items = list(reconcile_result.get("items") or [])
    differences = sum(
        1 for item in items
        if item.get("status") == ReconciliationItemStatus.DIFFERENCE)
    pending = sum(
        1 for item in items
        if item.get("status") == ReconciliationItemStatus.PENDING_REVIEW)
    summary = dict(reconcile_result.get("summary") or {})

    confirmed_errors = [
        _enrich_confirmed(item) for item in items
        if item.get("status") == ReconciliationItemStatus.DIFFERENCE
    ]
    pending_classification = [
        item for item in items
        if item.get("status") == ReconciliationItemStatus.PENDING_REVIEW
    ]
    history_rows = _enrich_history(history_errors)
    if history_error:
        history_count = None
        history_note = (
            history_error if "历史回放未运行" in history_error
            else f"历史回放未运行：{history_error}"
        )
    else:
        history_count = len(history_rows)
        history_note = history_errors_note(history_count)

    states = []
    if differences:
        states.append(BUSINESS_STATE_DIFFERENCES)
    if pending:
        states.append(BUSINESS_STATE_NEEDS_REVIEW)
    if not states:
        states.append(BUSINESS_STATE_VERIFIED_IN_SCOPE)
    state_labels = [BUSINESS_STATE_LABELS[state] for state in states]

    # 证据身份只认显式标注：缺标/未知值计入 unclassified，绝不静默算成独立验证
    independent_items = sum(
        1 for item in items if item.get("evidence_identity") == "independent"
    )
    self_evident_items = sum(
        1 for item in items if item.get("evidence_identity") == "self_evident"
    )
    unclassified_items = len(items) - independent_items - self_evident_items

    coverage = reconcile_result.get("coverage") or {}
    sections = list(coverage.get("sections") or [])
    skipped = list(coverage.get("skipped") or [])

    if differences and pending:
        note = (
            f"已证实账务错误 {differences} 项、分类待确认 {pending} 项；"
            "两类分开显示，分类待确认不等于已证实错账，均须逐项处理。"
        )
    elif differences:
        note = (
            f"已证实账务错误 {differences} 项；仅表示本次已核范围内发现差异，"
            "未覆盖范围见跳过原因。"
        )
    elif pending:
        note = (
            f"分类待确认 {pending} 项；分类待确认不等于已证实错账，"
            "未覆盖范围见跳过原因。"
        )
    else:
        note = (
            "观察期（试运行）：本次已核范围相符，不显示全量通过，不代表全账无误；"
            "未覆盖范围见跳过原因。"
        )

    base_instruction = reconcile_result.get("ai_instruction") or ""
    ai_instruction = (
        base_instruction
        + " 观察期（试运行）不显示全量通过；放行条件已接入月结阻断；"
          "confirmed_errors 为已证实账务错误，"
          "pending_classification 为分类待确认（不等于已证实错账），两者分开显示；"
          "history_errors 为影响当前余额的历史错误，持续显示。"
    )

    return {
        "key": "business_reconciliation",
        "label": "业务核对",
        "state": states[0],
        "state_label": state_labels[0],
        "states": states,
        "state_labels": state_labels,
        "has_differences": differences > 0,
        "has_pending": pending > 0,
        "run": True,
        "trial_run": True,
        "observation_state": OBSERVATION_STATE,
        "observation_label": OBSERVATION_LABEL,
        "full_pass": False,
        "summary": summary,
        "coverage": {
            "sections": sections,
            "skipped": skipped,
            "note": coverage.get("note") or "",
        },
        "verification": {
            "independent_items": independent_items,
            "self_evident_items": self_evident_items,
            "unclassified_items": unclassified_items,
            "self_evident_counted_as_independent": False,
            "note": (
                "同源复算（self_evident）只证明复算一致，不计入独立验证；"
                "未标注证据身份的项计入 unclassified，不静默算成独立验证；"
                "本次已核范围相符只表示已核范围内未发现差异，未覆盖范围见跳过原因。"
            ),
        },
        "items": items,
        "confirmed_errors": confirmed_errors,
        "pending_classification": pending_classification,
        "confirmed_error_count": len(confirmed_errors),
        "pending_classification_count": len(pending_classification),
        "history_errors": history_rows,
        "history_error": history_error,
        "history_error_count": history_count,
        "history_note": history_note,
        "history_resolved": list(history_resolved or []),
        "history_resolved_count": len(history_resolved or []),
        "release_policy": release_policy,
        "status": reconcile_result.get("status"),
        "reason": None,
        "note": note,
        "ai_instruction": ai_instruction,
    }

def resolve_as_of_and_day(as_of_date: Any) -> tuple[Optional[date_cls], date_cls]:
    """返回 (传给独立核对的截止日期, 报表基准日)。不传截止日期按当前全量核对。"""
    if as_of_date is None:
        return None, date_cls.today()
    if isinstance(as_of_date, datetime):
        day = as_of_date.date()
    elif isinstance(as_of_date, date_cls):
        day = as_of_date
    elif isinstance(as_of_date, str):
        day = datetime.strptime(as_of_date, "%Y-%m-%d").date()
    else:
        raise TypeError(f"不支持的截止日期类型：{type(as_of_date).__name__}")
    return day, day

def _history_check(
    db: Any, account_id: int, period: str, as_of_day: date_cls,
) -> tuple[list, Optional[str], Optional[dict], list]:
    """回放截至 period 的历史错误：只取影响当前余额的活跃差异，不把错误余额当基准。

    传入 as_of_day 作为回放截止日：日报与更正后复核不借用截止日之后的更正。
    已核清的差异带解除月份与独立依据单列，供页面查看，不与未结项混在一起。
    """
    try:
        from services.history_replay import replay_history
        history = replay_history(
            db, account_id, start_month=period, end_month=period,
            cutoff_date=as_of_day,
        )
    except BusinessError as error:
        return [], f"历史回放未运行：{error.message}", None, []
    except Exception:  # noqa: BLE001 - 异常原文不进核对结果（Error-AP1）
        return [], "历史回放未运行：数据读取失败", None, []
    resolved = []
    for row in history.get("anomalies") or []:
        if row.get("status") != "corrected" or not row.get("resolution_evidence"):
            continue
        enriched = dict(row)
        enriched["cleared_in_month"] = row.get("corrected_in_month")
        resolved.append(enriched)
    return (
        collect_current_balance_history_errors(history),
        None,
        history.get("release_policy"),
        resolved,
    )


class InventoryCacheObservation(TypedDict):
    """Persisted actual quantities/amounts, never the basis of expected value."""

    quantity: Optional[int]
    average_cost: Optional[Decimal]
    total_value: Optional[Decimal]


@dataclass(frozen=True)
class ActualCacheObservations:
    """Current comparison observations from the read-only export adapter.

    None means no observation for that cutoff, not an empty book or a zero value.
    The independent service computes expectations from effective source facts;
    these snapshots only supply the actual side of the comparisons.
    """

    inventory_snapshot: Optional[dict[int, InventoryCacheObservation]]
    bank_balance_snapshot: Optional[dict[int, Decimal]]


def read_business_check(db: Any, account_id: int, as_of: Optional[date_cls],
                        as_of_day: date_cls, period: str, *,
                        actual_observations: ActualCacheObservations) -> dict:
    """Compare supplied actual observations to independently reconstructed facts."""
    try:
        result = reconcile(
            db, account_id, as_of=as_of,
            inventory_snapshot=actual_observations.inventory_snapshot,
            bank_balance_snapshot=actual_observations.bank_balance_snapshot,
        )
    except BusinessError as error:
        return business_check_view(None, error=f"业务核对未运行：{error.message}")
    except Exception:  # noqa: BLE001 - 异常原文不进核对结果（Error-AP1）
        return business_check_view(None, error="业务核对未运行：数据读取失败")
    history_errors, history_error, release_policy, history_resolved = _history_check(
        db, account_id, period, as_of_day)
    return business_check_view(
        result, history_errors=history_errors, history_error=history_error,
        release_policy=release_policy, history_resolved=history_resolved)
