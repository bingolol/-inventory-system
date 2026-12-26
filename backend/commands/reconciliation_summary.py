"""报表页、月结预览与助手共用的核对结果（只读）。

四行分项（报表页、月结预览和助手读同一份，只用于说明、定位和阻断，不改报表原值）：
- 资产负债表等式：保留原判断与接口字段（valid/identity/missing_fields/result/rules/
  ai_instruction），提示改为有边界的说明；同源复算标 self_evident，不计入独立验证。
- 业务核对：跨单据独立核对按四态展示（本次已核范围相符、有差异、待核、未运行），
  有差异与待核可同时存在，并带出覆盖范围与跳过原因；未运行不冒充通过。
- 银行对账：未建调节表显示「未对账」，读取失败不冒充已对账。
- 月结：展示该属期能否结账与阻断原因；月结阻断口径仍归月结预检，不在这里另判。
- 观察期与放行条件：每条规则只报告并显式标注「试运行」，不显示全量通过；
  已证实账务错误与分类待确认分开显示；影响当前余额的历史错误持续显示；
  放行阻断条件（已证实漏冲、重复入账、对象错配、无法解释的内部差异、关键事实
  缺失或读取失败）逐项写明原因，仅缺外部调节表显示「未对账」不阻断，已有调节表
  未确认仍阻断。

L4 快照（库存明细与银行账户余额）在本模块（出口层）读取后交给服务层；
按截止日期核对且截止日早于今天时，缓存是当前值，不参与历史口径比较。
"""
from __future__ import annotations

from datetime import date as date_cls, datetime
from typing import Any, Optional

from enums import (
    BANK_RECONCILIATION_STATE_LABELS,
    BUSINESS_RECONCILIATION_STATE_LABELS,
    RECONCILIATION_ROW_STATE_LABELS,
    BankReconciliationState,
    BusinessReconciliationState,
    ReconciliationItemStatus,
    ReconciliationRowState,
)
from errors import BusinessError
from lineage import reads
from models import BankAccount, Inventory
from services.accounting_checks import balance_sheet_check
from services.independent_reconciliation import reconcile
from services.observation_period import (
    CONDITION_LABELS,
    CONDITION_UNEXPLAINED_DIFFERENCE,
    OBSERVATION_LABEL,
    OBSERVATION_STATE,
    classify_item_condition,
    collect_current_balance_history_errors,
    evaluate_release_conditions,
    history_errors_note,
    observation_view,
)

# 业务核对四态词表唯一入口在 enums.py（经 /api/enums 下发），这里只做别名引用
BUSINESS_STATE_VERIFIED_IN_SCOPE = BusinessReconciliationState.VERIFIED_IN_SCOPE
BUSINESS_STATE_DIFFERENCES = BusinessReconciliationState.DIFFERENCES
BUSINESS_STATE_NEEDS_REVIEW = BusinessReconciliationState.NEEDS_REVIEW
BUSINESS_STATE_NOT_RUN = BusinessReconciliationState.NOT_RUN

BUSINESS_STATE_LABELS = BUSINESS_RECONCILIATION_STATE_LABELS

EQUATION_BOUNDARY = (
    "资产负债表等式成立只证明同一总账的两种算法复算一致，标 self_evident，"
    "不计入独立验证，不代表账务无误；能否继续以业务核对、银行对账和月结结论为准。"
)

SUMMARY_SCOPE = (
    "核对结果只用于说明、定位和阻断，不改报表原值；报表页、月结预览和助手读同一份；"
    "观察期（试运行）不显示全量通过；放行条件已接入月结阻断。"
)

SUMMARY_AI_INSTRUCTION = (
    "核对结果只用于说明、定位和阻断，不改报表原值。资产负债表等式成立只证明同一总账的"
    "两种算法复算一致（self_evident），不计入独立验证，不代表账务无误，不能说可以继续。"
    "业务核对四态：verified_in_scope 本次已核范围相符、differences_found 有差异、"
    "needs_review 待核、not_run 未运行；有差异与待核可同时存在，须同时给出覆盖范围与跳过"
    "原因。银行对账 not_started 显示未对账，不能读作已对账；月结能否执行以 blockers 为准。"
    "观察期（试运行）不显示全量通过；放行条件已接入月结预览与执行："
    "release_conditions.ready=false 时月结被拦下并按 blockers 写明原因；"
    "confirmed_errors 为已证实账务错误，pending_classification 为分类待确认"
    "（不等于已证实错账），两者分开显示；history_errors 为影响当前余额的历史错误，"
    "持续显示，不把初次扫描得到的错误余额当作正确基准；已有调节表未确认仍阻断，"
    "仅缺外部调节表显示未对账。"
)

SUMMARY_SOURCES = [
    "services.accounting_checks.balance_sheet_check",
    "services.independent_reconciliation.reconcile",
    "services.history_replay.replay_history",
    "services.observation_period.evaluate_release_conditions",
    "commands.month_end.read_bank_reconciliation_status",
    "commands.month_end_preview.preview_month_close",
]


def equation_check_view(check_result: dict) -> dict:
    """资产负债表等式行：保留原判断与接口字段，补齐状态与有边界的说明。"""
    valid = check_result.get("valid")
    missing_fields = list(check_result.get("missing_fields") or [])
    if valid is True:
        state = ReconciliationRowState.BALANCED
    elif valid is False and missing_fields:
        state = ReconciliationRowState.INDETERMINATE
    elif valid is False:
        state = ReconciliationRowState.UNBALANCED
    else:
        state = ReconciliationRowState.UNAVAILABLE
    state_label = RECONCILIATION_ROW_STATE_LABELS[state]

    ai_instruction = check_result.get("ai_instruction")
    if valid is True:
        ai_instruction = EQUATION_BOUNDARY
    note = EQUATION_BOUNDARY if valid is True else (
        "；".join(str(v) for v in (check_result.get("violations") or []))
        or EQUATION_BOUNDARY
    )
    return {
        "key": "balance_sheet_equation",
        "label": "资产负债表等式",
        "state": state,
        "state_label": state_label,
        "valid": valid,
        "identity": check_result.get("identity") or "self_evident",
        "independent": False,
        "missing_fields": missing_fields,
        "violations": list(check_result.get("violations") or []),
        "result": check_result.get("result"),
        "rules": list(check_result.get("rules") or []),
        "ai_instruction": ai_instruction,
        "accounting_rule": check_result.get("accounting_rule"),
        "boundary": EQUATION_BOUNDARY,
        "note": note,
        "route": "/financial-reports?tab=balance-sheet",
        "route_label": "查看对应科目明细",
    }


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


def bank_reconciliation_view(bank_info: Optional[dict], *,
                             error: Optional[str] = None) -> dict:
    """银行对账行：未建调节表显示「未对账」，读取失败不冒充已对账。"""
    if bank_info is None:
        message = error or "银行对账状态读取失败，给不出结论"
        return {
            "key": "bank_reconciliation",
            "label": "银行对账",
            "state": BankReconciliationState.UNAVAILABLE,
            "state_label": BANK_RECONCILIATION_STATE_LABELS[
                BankReconciliationState.UNAVAILABLE],
            "all_confirmed": False,
            "blocking": True,
            "account_count": None,
            "items": [],
            "note": message,
            "route": "/bank-reconcile",
            "route_label": "查看对应银行账户的调节表",
        }

    state = bank_info.get("state") or BankReconciliationState.UNAVAILABLE
    label = BANK_RECONCILIATION_STATE_LABELS.get(state, state)
    note = bank_info.get("note") or ""
    if state == BankReconciliationState.NOT_STARTED and "未对账" not in note:
        note = f"未对账：{note}" if note else "未对账"
    return {
        "key": "bank_reconciliation",
        "label": "银行对账",
        "state": state,
        "state_label": label,
        "all_confirmed": bool(bank_info.get("all_confirmed")),
        "blocking": bool(bank_info.get("blocking")),
        "account_count": bank_info.get("account_count"),
        "items": list(bank_info.get("items") or []),
        "note": note,
        "route": "/bank-reconcile",
        "route_label": "查看对应银行账户的调节表",
    }


def month_end_view(preview_core: dict) -> dict:
    """月结行：只表达该属期能否结账与阻断原因，不另判月结口径。"""
    closed_state = preview_core.get("closed_state") or {}
    closed = bool(closed_state.get("closed"))
    can_close = bool(preview_core.get("can_close"))
    blockers = list(preview_core.get("blockers") or [])
    if closed:
        state = ReconciliationRowState.CLOSED
    elif can_close:
        state = ReconciliationRowState.READY
    else:
        state = ReconciliationRowState.BLOCKED
    state_label = RECONCILIATION_ROW_STATE_LABELS[state]
    messages = [str(b.get("message")) for b in blockers if b.get("message")]
    note = "；".join(messages) if messages else (closed_state.get("note") or "")
    return {
        "key": "month_end",
        "label": "月结",
        "state": state,
        "state_label": state_label,
        "period": preview_core.get("period"),
        "can_close": can_close,
        "closed": closed,
        "closed_state": {
            "period": closed_state.get("period"),
            "closed": closed,
            "label": closed_state.get("label"),
        },
        "blockers": blockers,
        "note": note,
        "route": "/period-end-tax?tab=close",
        "route_label": "查看差异，按原单处理后重新核对",
    }


def _unavailable_month_end(period: Optional[str], reason: str) -> dict:
    return {
        "key": "month_end",
        "label": "月结",
        "state": ReconciliationRowState.UNAVAILABLE,
        "state_label": RECONCILIATION_ROW_STATE_LABELS[ReconciliationRowState.UNAVAILABLE],
        "period": period,
        "can_close": None,
        "closed": None,
        "closed_state": None,
        "blockers": [],
        "note": reason,
        "route": "/period-end-tax?tab=close",
        "route_label": "查看差异，按原单处理后重新核对",
    }


def _assemble_summary(*, period: Optional[str], as_of: str, full_check: bool,
                      equation: dict, business: dict, bank: dict,
                      month_end: dict, observation: dict,
                      release_conditions: dict) -> dict:
    return {
        "check": "reconciliation_summary",
        "check_label": "核对结果",
        "read_only": True,
        "as_of": as_of,
        "period": period,
        "full_check": full_check,
        "scope": SUMMARY_SCOPE,
        "observation": observation,
        "release_conditions": release_conditions,
        "checks": [equation, business, bank, month_end],
        "verification": {
            "self_evident": ["balance_sheet_equation"],
            "independent": ["business_reconciliation"],
            "note": (
                "资产负债表等式为同一总账的两种算法复算一致（self_evident），"
                "不计入独立验证；业务核对基于原单、有效退货与获准撤销记录、"
                "期初版本、收付款与资金流水等独立依据。"
            ),
        },
        "ai_instruction": SUMMARY_AI_INSTRUCTION,
        "sources": list(SUMMARY_SOURCES),
    }


def degraded_reconciliation_summary(period: Optional[str], reason: str) -> dict:
    """异常账态降级包：核对未运行，各分项不给通过结论。"""
    equation = equation_check_view({
        "valid": None,
        "identity": "self_evident",
        "violations": [reason],
        "ai_instruction": "STOP_RETRYING. 核对未运行，不能读作账务无误。",
    })
    business = business_check_view(None, error=reason)
    bank = bank_reconciliation_view(None, error=reason)
    month_end = _unavailable_month_end(period, reason)
    observation = observation_view(enforce=True)
    release_conditions = evaluate_release_conditions(
        business=business, bank=bank, include_bank=True, enforce=True,
    )
    return _assemble_summary(
        period=period, as_of=None, full_check=False,
        equation=equation, business=business, bank=bank, month_end=month_end,
        observation=observation, release_conditions=release_conditions,
    )


def _resolve_as_of_and_day(as_of_date: Any) -> tuple[Optional[date_cls], date_cls]:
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


@reads(Inventory.quantity_l4)
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(BankAccount.balance_l4)
def _business_check(db: Any, account_id: int, as_of: Optional[date_cls],
                    as_of_day: date_cls, period: str) -> dict:
    inventory_snapshot = None
    bank_balance_snapshot = None
    if as_of is None or as_of_day >= date_cls.today():
        inventory_snapshot = {
            row.product_id: {
                "quantity": row.quantity_l4,
                "average_cost": row.average_cost_l4,
                "total_value": row.total_value_l4,
            }
            for row in db.query(Inventory).filter(
                Inventory.account_id == account_id).all()
        }
        bank_balance_snapshot = {
            row.id: row.balance_l4
            for row in db.query(BankAccount).filter(
                BankAccount.account_id == account_id).all()
        }
    try:
        result = reconcile(
            db, account_id, as_of=as_of,
            inventory_snapshot=inventory_snapshot,
            bank_balance_snapshot=bank_balance_snapshot,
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


def build_business_check(
    db: Any,
    account_id: int,
    as_of_date: Any = None,
    *,
    period: Optional[str] = None,
) -> dict:
    """业务核对行（独立核对 + 当前余额历史错误）：报表页与月结放行核对共用。

    as_of_date / period 口径与 build_reconciliation_summary 一致；月结预检与执行
    传入属期末日与属期，保证预览、执行和报表页读同一份业务核对结果。
    """
    as_of, as_of_day = _resolve_as_of_and_day(as_of_date)
    period = period or as_of_day.strftime("%Y-%m")
    return _business_check(db, account_id, as_of, as_of_day, period)


def build_reconciliation_summary(
    db: Any,
    account_id: int,
    as_of_date: Any = None,
    *,
    period: Optional[str] = None,
    month_end_preview: Optional[dict] = None,
    precomputed_business: Optional[dict] = None,
) -> dict:
    """核对结果唯一入口：报表页、月结预览和助手共用同一份。

    as_of_date 不传按当前全量核对（含 L4 缓存快照）；传日期按截止日核对，
    截止日早于今天时不把当前缓存当历史值。period 不传按基准日所在月。
    month_end_preview 由月结预检传入自己已算好的预检包，避免重复计算与递归；
    precomputed_business 由月结预检传入已算好的业务核对行，避免同一请求重复核对。
    """
    as_of, as_of_day = _resolve_as_of_and_day(as_of_date)
    as_of_str = as_of_day.isoformat()
    period = period or as_of_day.strftime("%Y-%m")

    try:
        raw_equation = balance_sheet_check(db, account_id, as_of_str)
    except BusinessError as error:
        raw_equation = {
            "valid": None,
            "identity": "self_evident",
            "violations": [error.message],
            "ai_instruction": "STOP_RETRYING. 核对未运行，不能读作账务无误。",
        }
    except Exception:  # noqa: BLE001 - 异常原文不进核对结果（Error-AP1）
        raw_equation = {
            "valid": None,
            "identity": "self_evident",
            "violations": ["生成资产负债表失败"],
            "ai_instruction": "STOP_RETRYING. 核对未运行，不能读作账务无误。",
        }
    equation = equation_check_view(raw_equation)

    business = (
        precomputed_business
        if precomputed_business is not None
        else _business_check(db, account_id, as_of, as_of_day, period)
    )

    preview_core = month_end_preview
    month_end_error = None
    if preview_core is None:
        try:
            from commands.month_end_preview import preview_month_close
            preview_core = preview_month_close(
                db, account_id, period, cutoff_date=as_of_day)
        except BusinessError as error:
            month_end_error = f"月结预检读取失败：{error.message}"
        except Exception:  # noqa: BLE001 - 异常原文不进核对结果（Error-AP1）
            month_end_error = "月结预检读取失败：数据读取失败"

    if preview_core is not None:
        bank = bank_reconciliation_view(preview_core.get("bank_reconciliation"))
        month_end = month_end_view(preview_core)
    else:
        bank = bank_reconciliation_view(None, error=month_end_error)
        month_end = _unavailable_month_end(period, month_end_error)

    observation = observation_view(enforce=True)
    release_conditions = evaluate_release_conditions(
        business=business,
        bank=bank,
        history_error=business.get("history_error"),
        include_bank=True,
        enforce=True,
    )

    return _assemble_summary(
        period=period, as_of=as_of_str, full_check=as_of is None,
        equation=equation, business=business, bank=bank, month_end=month_end,
        observation=observation, release_conditions=release_conditions,
    )
