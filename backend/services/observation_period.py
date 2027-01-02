"""观察期试运行与月结放行条件（只读）。

口径：
- 每条核对规则先只报告：显式标注「试运行」，不显示全量通过；已知错例能检出、
  正常样例不误拦、历史差异有逐项处置路径后再启用阻断。
- 影响当前余额的历史错误持续显示：不把初次扫描得到的错误余额定为正确基准，
  已更正前不消失。
- 放行条件：已证实的漏冲、重复入账、对象错配、无法解释的内部差异，以及执行
  必查项所需的关键事实缺失或读取失败，均列为月结阻断原因并写明原因；仅缺外部
  调节表沿用现有规则显示「未对账」不阻断；已有调节表未确认仍阻断。
- 分类待确认（待核事项）与已证实账务错误分开显示，不当作已证实错账，也不单独
  成为放行阻断条件。

单一真相源：差异项与覆盖范围取自 services.reconciliation_business.business_check_view
（其上游是 services.independent_reconciliation.reconcile）；历史错误取自
services.history_replay.replay_history；银行对账状态取自
commands.month_end_read.read_bank_reconciliation_status 的聚合视图。本模块只读，不写
任何业务数据。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from errors import ErrorCode
from services.reconciliation_types import Blocker
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

OBSERVATION_STATE = "trial_run"
OBSERVATION_LABEL = "试运行"

CONDITION_MISSED_REVERSAL = "confirmed_missed_reversal"
CONDITION_DUPLICATE_ENTRY = "duplicate_entry"
CONDITION_OBJECT_MISMATCH = "object_mismatch"
CONDITION_UNEXPLAINED_DIFFERENCE = "unexplained_internal_difference"
CONDITION_KEY_FACT_OR_READ_FAILURE = "key_fact_missing_or_read_failure"
CONDITION_BANK_UNCONFIRMED = "bank_reconciliation_unconfirmed"

CONDITION_LABELS = {
    CONDITION_MISSED_REVERSAL: "已证实漏冲",
    CONDITION_DUPLICATE_ENTRY: "重复入账",
    CONDITION_OBJECT_MISMATCH: "对象错配",
    CONDITION_UNEXPLAINED_DIFFERENCE: "无法解释的内部差异",
    CONDITION_KEY_FACT_OR_READ_FAILURE: "关键事实缺失或读取失败",
    CONDITION_BANK_UNCONFIRMED: "已有调节表未确认",
}

SKIP_KIND_SCOPE = "scope"
SKIP_KIND_HISTORICAL_CUTOFF = "historical_cutoff"
SKIP_KIND_KEY_FACT_MISSING = "key_fact_missing"
SKIP_KIND_READ_FAILURE = "read_failure"

# 覆盖范围跳过项里属于「执行必查项所需关键事实缺失」的类型（其余跳过属口径范围
# 或按截止日跳过，不阻断）。
KEY_FACT_SKIP_KINDS = frozenset({SKIP_KIND_KEY_FACT_MISSING, SKIP_KIND_READ_FAILURE})

MISSED_REVERSAL_ROOT_CAUSES = frozenset({
    "receipt_voucher_active_after_reversal",
    "payment_voucher_active_after_reversal",
    "receipt_mirror_voucher_unexpected",
    "payment_mirror_voucher_unexpected",
    "cash_flow_voucher_active_after_reversal",
})
OBJECT_MISMATCH_CATEGORIES = frozenset({
    "receivable_by_customer",
    "payable_by_supplier",
    "bank_account_balance",
    "bank_fee_source",
    "order_voucher_partner",
    "return_voucher_partner",
    "settlement_target",
    "settlement_voucher_partner",
})
OBJECT_MISMATCH_NOTES = (
    "银行账户不一致",
    "资金方向不一致",
    "流水来源未指向本单据",
)

OBSERVATION_CRITERIA = (
    "已知错例能检出",
    "正常样例不误拦",
    "历史差异有逐项处置路径",
)
OBSERVATION_DISPOSAL = {
    "endpoint": "/api/accounting/correction-list",
    "label": "更正只读清单（可追溯原单、行、流水与凭证，登记正式业务接口）",
}
OBSERVATION_RULES = (
    {"key": "orders", "label": "销售、采购、退货", "section": "orders"},
    {"key": "inventory_cost", "label": "库存成本", "section": "inventory_cost"},
    {"key": "funds_counterparties", "label": "资金与往来", "section": "funds_counterparties"},
    {"key": "cash_flow", "label": "现金流", "section": "cash_flow"},
    {"key": "opening_report", "label": "期初与报表", "section": "opening_report"},
)

OBSERVATION_NOTE = (
    "观察期（试运行）：每条规则先只报告，不显示全量通过；已知错例能检出、正常样例不误拦、"
    "历史差异有逐项处置路径后再启用阻断。影响当前余额的历史错误持续显示，"
    "不能把初次扫描得到的错误余额定为正确基准。"
)
RELEASE_NOTE = (
    "观察期（试运行）：规则只报告，不显示全量通过。放行条件：已证实的漏冲、重复入账、"
    "对象错配、无法解释的内部差异，以及执行必查项所需的关键事实缺失或读取失败，"
    "均列为月结阻断原因；已有调节表未确认仍阻断；仅缺外部调节表沿用现有规则显示「未对账」；"
    "分类待确认与已证实账务错误分开显示，不当作已证实错账。"
)
RELEASE_NOTE_ENFORCED = (
    "观察期（试运行）不显示全量通过。放行条件已接入月结阻断：已证实的漏冲、重复入账、"
    "对象错配、无法解释的内部差异，以及执行必查项所需的关键事实缺失或读取失败，"
    "均阻断月结并写明原因；已有调节表未确认仍阻断；仅缺外部调节表沿用现有规则显示「未对账」；"
    "分类待确认与已证实账务错误分开显示，不当作已证实错账。"
)
RELEASE_AI_INSTRUCTION = (
    "观察期（试运行）只报告，不显示全量通过，不得把本次已核范围相符说成全账无误。"
    "confirmed_errors 为已证实账务错误，pending_classification 为分类待确认"
    "（不等于已证实错账），两者分开显示；release_conditions.ready=false 时按 blockers "
    "写明月结阻断原因；已有调节表未确认仍阻断，仅缺外部调节表显示未对账；"
    "影响当前余额的历史错误持续显示，不把初次扫描得到的错误余额当作正确基准。"
)
RELEASE_AI_INSTRUCTION_ENFORCED = (
    "观察期（试运行）不显示全量通过，不得把本次已核范围相符说成全账无误。"
    "放行条件已接入月结预览与执行：ready=false 时按 blockers 写明月结阻断原因并拦下月结。"
    "confirmed_errors 为已证实账务错误，pending_classification 为分类待确认"
    "（不等于已证实错账），两者分开显示；已有调节表未确认仍阻断，仅缺外部调节表显示未对账；"
    "影响当前余额的历史错误持续显示，不把初次扫描得到的错误余额当作正确基准。"
)
RELEASE_SOURCE = "services.observation_period.evaluate_release_conditions"
HISTORY_BASELINE_NOTE = (
    "影响当前余额的历史错误持续显示；不把初次扫描得到的错误余额当作正确基准，"
    "已更正前不消失。"
)


def observation_brief() -> dict:
    """核对接口附带的观察期简报：试运行、只报告、不宣称全量通过。"""
    return {
        "trial_run": True,
        "observation_state": OBSERVATION_STATE,
        "observation_label": OBSERVATION_LABEL,
        "full_pass": False,
    }


def observation_view(enforce: bool = False) -> dict:
    """观察期视图：每条规则只报告、显式标注「试运行」。

    观察期规则本身不阻断月结；月结阻断由放行条件（enforce=True 时启用）负责。
    两个口径分开写明，避免界面把「观察期规则只报告」误读成「月结不阻断」。
    """
    scope_note = (
        "观察期规则只报告、不参与月结阻断；月结阻断由下方放行条件判定，当前已启用月结阻断。"
        if enforce else
        "观察期规则只报告、不参与月结阻断；放行条件当前未启用阻断，也只报告。"
    )
    return {
        "state": OBSERVATION_STATE,
        "state_label": OBSERVATION_LABEL,
        "report_only": True,
        "blocking_enabled": False,
        "blocking_scope": "observation_rules",
        "release_blocking_enabled": enforce,
        "scope_note": scope_note,
        "full_pass": False,
        "note": OBSERVATION_NOTE,
        "criteria": list(OBSERVATION_CRITERIA),
        "disposal": dict(OBSERVATION_DISPOSAL),
        "rules": [
            {
                "key": rule["key"],
                "label": rule["label"],
                "section": rule["section"],
                "observation_state": OBSERVATION_STATE,
                "observation_label": OBSERVATION_LABEL,
                "report_only": True,
                "blocking_enabled": False,
                "criteria": list(OBSERVATION_CRITERIA),
                "disposal_endpoint": OBSERVATION_DISPOSAL["endpoint"],
            }
            for rule in OBSERVATION_RULES
        ],
        "source": "services.observation_period.OBSERVATION_RULES",
    }


def _as_decimal(value: Any) -> Optional[Decimal]:
    """把金额/数量展示值转 Decimal；缺值返回 None，不补零。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _is_integer_multiple(actual: Decimal, expected: Decimal) -> bool:
    if expected <= 0 or actual <= 0 or actual <= expected:
        return False
    ratio = actual / expected
    nearest = ratio.to_integral_value(rounding=ROUND_HALF_UP)
    if nearest < 2:
        return False
    return abs(actual - expected * nearest) <= MONEY_TOLERANCE


def _is_duplicate_entry(item: dict) -> bool:
    related_vouchers = item.get("related_vouchers") or []
    if len(related_vouchers) >= 2:
        return True
    expected = _as_decimal(item.get("expected_value"))
    actual = _as_decimal(item.get("actual_value"))
    if expected is None or actual is None:
        return False
    return _is_integer_multiple(actual, expected)


def _is_object_mismatch(item: dict) -> bool:
    if item.get("category") in OBJECT_MISMATCH_CATEGORIES:
        return True
    notes = item.get("notes") or []
    return any(marker in str(note) for note in notes for marker in OBJECT_MISMATCH_NOTES)


def classify_item_condition(item: dict) -> Optional[str]:
    """把已证实差异项归入放行阻断条件；分类待确认（待核）返回 None。"""
    if item.get("status") != "difference":
        return None
    if item.get("root_cause") in MISSED_REVERSAL_ROOT_CAUSES:
        return CONDITION_MISSED_REVERSAL
    # 对象错配有直接依据。核销两端各有一张凭证，凭证数量不能推翻该结论。
    if _is_object_mismatch(item):
        return CONDITION_OBJECT_MISMATCH
    if _is_duplicate_entry(item):
        return CONDITION_DUPLICATE_ENTRY
    return CONDITION_UNEXPLAINED_DIFFERENCE


def history_errors_note(count: int) -> str:
    """影响当前余额的历史错误提示。"""
    return (
        f"影响当前余额的历史错误 {count} 项持续显示；"
        "不把初次扫描得到的错误余额当作正确基准，已更正前不消失。"
    )


def collect_current_balance_history_errors(history: dict) -> list:
    """从历史回放结果取影响当前余额的历史错误。

    只保留截至回放最后月份仍为 active 的差异；已更正或更早月份已不再出现的差异
    不列入。首次异常月份与历史结转标记原样保留，便于逐项追溯处置。
    """
    months = history.get("months") or []
    if not months:
        return []
    latest_month = months[-1].get("month")
    if latest_month is None:
        return []
    rows = []
    for anomaly in history.get("anomalies") or []:
        if anomaly.get("status") != "active":
            continue
        anomaly_months = anomaly.get("months") or []
        if not anomaly_months:
            continue
        last_row = anomaly_months[-1]
        if last_row.get("month") != latest_month:
            continue
        first_month = anomaly.get("first_anomaly_month") or anomaly_months[0].get("month")
        first_anomaly = anomaly.get("first_anomaly") or {}
        source_document = anomaly.get("source_document") or {}
        condition_item = {
            **first_anomaly,
            "category": anomaly.get("category"),
            "root_cause": anomaly.get("root_cause"),
            "source_document": source_document,
            "status": "difference",
        }
        condition = classify_item_condition(condition_item) or CONDITION_UNEXPLAINED_DIFFERENCE
        rows.append({
            "key": anomaly.get("key"),
            "round": anomaly.get("round", 1),
            "section": anomaly.get("section"),
            "section_label": anomaly.get("section_label"),
            "category": anomaly.get("category"),
            "category_label": anomaly.get("category_label"),
            "root_cause": anomaly.get("root_cause"),
            "root_cause_label": anomaly.get("root_cause_label"),
            "source_document": source_document,
            "first_anomaly_month": first_month,
            "first_anomaly_date": anomaly.get("first_anomaly_date"),
            "last_confirmed_month": anomaly.get("last_confirmed_month") or last_row.get("last_confirmed_month"),
            "last_confirmed_amount": (
                anomaly.get("last_confirmed_amount")
                if anomaly.get("last_confirmed_amount") is not None
                else last_row.get("last_confirmed_amount")
            ),
            "current_difference_amount": anomaly.get("current_difference_amount"),
            "last_seen_month": anomaly.get("last_seen_month") or latest_month,
            "lifecycle": last_row.get("lifecycle"),
            "lifecycle_label": last_row.get("lifecycle_label"),
            "unreviewed_reason": anomaly.get("unreviewed_reason"),
            "unreviewed_kind": anomaly.get("unreviewed_kind"),
            "carried_over": first_month != latest_month,
            "difference_amount": last_row.get("difference_amount"),
            "difference_direction": last_row.get("difference_direction"),
            "affects_current_balance": True,
            "status": "active",
            "basis": first_anomaly.get("basis"),
            "handling_entry": first_anomaly.get("handling_entry"),
            "evidence_identity": anomaly.get("evidence_identity"),
            "blocking_condition": condition,
            "blocking_condition_label": CONDITION_LABELS[condition],
            "baseline_note": HISTORY_BASELINE_NOTE,
        })
    return rows


def _reason_text(row: dict) -> str:
    doc = row.get("source_document") or {}
    doc_label = doc.get("route_label") or doc.get("no") or ""
    label = row.get("category_label") or row.get("category") or "差异项"
    cause = row.get("root_cause_label") or ""
    parts = [part for part in (doc_label, label, cause) if part]
    text = " ".join(parts) if parts else str(row.get("key") or "差异项")
    amount = row.get("difference_amount")
    if amount is not None:
        text += f"（差额 {amount}）"
    return text


def _confirmed_message(condition: str, rows: list) -> str:
    shown = rows[:5]
    reasons = "；".join(_reason_text(row) for row in shown)
    suffix = f" 等 {len(rows)} 项" if len(rows) > 5 else ""
    return (
        f"{CONDITION_LABELS[condition]}：{reasons}{suffix}；"
        "请按原单处理后重新核对。"
    )


def _blocker_item(row: dict) -> dict:
    doc = row.get("source_document") or {}
    source_document = None
    if doc:
        source_document = {
            "kind": doc.get("kind"),
            "id": doc.get("id"),
            "no": doc.get("no"),
            "route": doc.get("route"),
            "route_label": doc.get("route_label"),
        }
    return {
        "key": row.get("key"),
        "round": row.get("round"),
        "category": row.get("category"),
        "category_label": row.get("category_label"),
        "root_cause": row.get("root_cause"),
        "root_cause_label": row.get("root_cause_label"),
        "difference_amount": row.get("difference_amount"),
        "difference_direction": row.get("difference_direction"),
        "first_anomaly_month": row.get("first_anomaly_month"),
        "last_confirmed_month": row.get("last_confirmed_month"),
        "last_confirmed_amount": row.get("last_confirmed_amount"),
        "current_difference_amount": row.get("current_difference_amount"),
        "last_seen_month": row.get("last_seen_month"),
        "lifecycle": row.get("lifecycle"),
        "unreviewed_reason": row.get("unreviewed_reason"),
        "unreviewed_kind": row.get("unreviewed_kind"),
        "source_document": source_document,
        "blocking_condition": row.get("blocking_condition"),
        "blocking_condition_label": row.get("blocking_condition_label"),
    }


def _blocker(*, condition: str, message: str, detail_kind: str,
             enforced: bool, item_keys: list, items: list) -> Blocker:
    return {
        "code": ErrorCode.OBSERVATION_BLOCKED.value,
        "condition": condition,
        "condition_label": CONDITION_LABELS[condition],
        "message": message,
        "source": RELEASE_SOURCE,
        "detail_kind": detail_kind,
        "enforced": enforced,
        "item_keys": list(item_keys),
        "items": list(items),
    }


def evaluate_release_conditions(
    *,
    business: Optional[dict] = None,
    bank: Optional[dict] = None,
    history_error: Optional[str] = None,
    extra_read_errors: Optional[list] = None,
    include_bank: bool = True,
    enforce: bool = False,
) -> dict:
    """评估月结放行条件（只读）。

    business 为 services.reconciliation_business.business_check_view 的输出（含
    confirmed_errors / pending_classification / history_errors / coverage.skipped）。
    返回 ready（放行条件是否全部满足）、blockers（每项写明条件与原因）等。

    enforce=False 为观察期展示模式：只报告、blocking_enabled=False，不显示全量通过；
    enforce=True 为月结放行阻断模式（月结预览、执行与强制重算共用）：已证实错误与
    关键事实缺失/读取失败全部 enforced=True，blocking_enabled=True，仍不显示全量通过。
    已有调节表未确认沿用现有规则直接阻断（enforced=True）。
    """
    blockers: list = []
    confirmed_errors: list = []
    pending: list = []
    missing_facts: list = []
    read_failures: list = []

    if business is None:
        read_failures.append("业务核对未运行")
    elif not business.get("run"):
        reason = business.get("reason") or "原因未知"
        read_failures.append(f"业务核对未运行：{reason}")
    else:
        pending = list(business.get("pending_classification") or [])
        history_rows = list(business.get("history_errors") or [])
        history_by_key = {}
        for row in history_rows:
            key = row.get("key")
            if key and key not in history_by_key:
                history_by_key[key] = row
        merged_history_keys = set()
        confirmed_errors = []
        for row in business.get("confirmed_errors") or []:
            merged = dict(row)
            key = merged.get("key")
            history_row = history_by_key.get(key) if key else None
            if history_row is not None and key not in merged_history_keys:
                # 本期差异与历史旧错是同一对象：按对象去重，并带上首次/最后确认进度
                merged_history_keys.add(key)
                merged.update({
                    "round": history_row.get("round"),
                    "first_anomaly_month": history_row.get("first_anomaly_month"),
                    "first_anomaly_date": history_row.get("first_anomaly_date"),
                    "last_confirmed_month": history_row.get("last_confirmed_month"),
                    "last_confirmed_amount": history_row.get("last_confirmed_amount"),
                    "current_difference_amount": history_row.get("current_difference_amount"),
                    "last_seen_month": history_row.get("last_seen_month"),
                    "lifecycle": history_row.get("lifecycle"),
                    "lifecycle_label": history_row.get("lifecycle_label"),
                    "unreviewed_reason": history_row.get("unreviewed_reason"),
                    "unreviewed_kind": history_row.get("unreviewed_kind"),
                })
            confirmed_errors.append(merged)
        for row in history_rows:
            key = row.get("key")
            if key and key in merged_history_keys:
                continue
            confirmed_errors.append(row)
        coverage = business.get("coverage") or {}
        for skip in coverage.get("skipped") or []:
            kind = skip.get("kind")
            if kind == SKIP_KIND_KEY_FACT_MISSING:
                missing_facts.append({
                    "section": skip.get("section"),
                    "object": skip.get("object"),
                    "reason": skip.get("reason"),
                })
            elif kind == SKIP_KIND_READ_FAILURE:
                read_failures.append(
                    f"{skip.get('object') or '核对'}：{skip.get('reason') or '读取失败'}"
                )

    if history_error:
        read_failures.append(history_error)
    for message in extra_read_errors or []:
        read_failures.append(str(message))

    bank_summary = None
    if include_bank and bank is not None:
        state = bank.get("state")
        bank_summary = {
            "state": state,
            "state_label": bank.get("state_label"),
            "blocking": bool(bank.get("blocking")),
            "unreconciled": state == "not_started",
            "note": bank.get("note"),
        }
        if state == "unavailable":
            read_failures.append(
                f"银行对账状态读取失败：{bank.get('note') or '读取失败'}"
            )
        elif state == "unconfirmed" or bank.get("blocking") is True:
            message = bank.get("note") or "已有银行调节表未确认，月结阻断"
            blockers.append(_blocker(
                condition=CONDITION_BANK_UNCONFIRMED,
                message=f"{CONDITION_LABELS[CONDITION_BANK_UNCONFIRMED]}：{message}",
                detail_kind="bank_unconfirmed",
                enforced=True,
                item_keys=[],
                items=[],
            ))

    grouped: dict = {}
    for item in confirmed_errors:
        condition = item.get("blocking_condition") or classify_item_condition(item)
        if condition is None:
            condition = CONDITION_UNEXPLAINED_DIFFERENCE
        grouped.setdefault(condition, []).append(item)
    for condition in (
        CONDITION_MISSED_REVERSAL,
        CONDITION_DUPLICATE_ENTRY,
        CONDITION_OBJECT_MISMATCH,
        CONDITION_UNEXPLAINED_DIFFERENCE,
    ):
        rows = grouped.get(condition)
        if not rows:
            continue
        blockers.append(_blocker(
            condition=condition,
            message=_confirmed_message(condition, rows),
            detail_kind="confirmed_error",
            enforced=enforce,
            item_keys=[row.get("key") for row in rows],
            items=[_blocker_item(row) for row in rows],
        ))

    key_fact_parts = []
    for row in missing_facts:
        key_fact_parts.append(
            f"关键事实缺失：{row.get('object') or '核对对象'}："
            f"{row.get('reason') or '缺少关键事实'}"
        )
    for text in read_failures:
        key_fact_parts.append(f"读取失败：{text}")
    if key_fact_parts:
        if missing_facts and read_failures:
            detail_kind = "missing_fact_and_read_failure"
        elif missing_facts:
            detail_kind = "missing_fact"
        else:
            detail_kind = "read_failure"
        blockers.append(_blocker(
            condition=CONDITION_KEY_FACT_OR_READ_FAILURE,
            message=(
                f"{CONDITION_LABELS[CONDITION_KEY_FACT_OR_READ_FAILURE]}："
                + "；".join(key_fact_parts)
            ),
            detail_kind=detail_kind,
            enforced=enforce,
            item_keys=[],
            items=missing_facts + [{"reason": text} for text in read_failures],
        ))

    ready = not blockers
    if enforce:
        if blockers:
            labels = "、".join(
                CONDITION_LABELS[blocker["condition"]] for blocker in blockers
            )
            summary_note = (
                f"发现 {len(blockers)} 项放行阻断条件：{labels}；"
                "月结预览与执行均会拦下并写明原因。"
            )
        else:
            summary_note = "未发现放行阻断条件；观察期不显示全量通过。"
        note = RELEASE_NOTE_ENFORCED
        ai_instruction = RELEASE_AI_INSTRUCTION_ENFORCED
    else:
        if blockers:
            labels = "、".join(
                CONDITION_LABELS[blocker["condition"]] for blocker in blockers
            )
            summary_note = (
                f"发现 {len(blockers)} 项放行阻断条件：{labels}；"
                "观察期只报告，不显示全量通过。"
            )
        else:
            summary_note = "未发现放行阻断条件；观察期只报告，不显示全量通过。"
        note = RELEASE_NOTE
        ai_instruction = RELEASE_AI_INSTRUCTION
    return {
        "observation_state": OBSERVATION_STATE,
        "observation_label": OBSERVATION_LABEL,
        "report_only": not enforce,
        "blocking_enabled": enforce,
        "ready": ready,
        "would_block_month_end": not ready,
        "blockers": blockers,
        "enforced_blockers": [b for b in blockers if b.get("enforced")],
        "confirmed_error_count": len(confirmed_errors),
        "pending_classification_count": len(pending),
        "missing_key_fact_count": len(missing_facts),
        "read_failure_count": len(read_failures),
        "pending_classification_separated": True,
        "bank": bank_summary,
        "summary_note": summary_note,
        "note": note,
        "ai_instruction": ai_instruction,
        "sources": [
            RELEASE_SOURCE,
            "services.reconciliation_business.business_check_view",
            "services.history_replay.replay_history",
            "commands.month_end_read.read_bank_reconciliation_status",
        ],
    }
