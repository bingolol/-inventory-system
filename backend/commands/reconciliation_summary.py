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

L4 快照（库存明细与银行账户余额）由 commands.reconciliation_observations 集中读取；
按截止日期核对且截止日早于今天时，缓存是当前值，不参与历史口径比较。
"""
from __future__ import annotations

from typing import Any, Optional

from enums import (
    BANK_RECONCILIATION_STATE_LABELS,
    RECONCILIATION_ROW_STATE_LABELS,
    BankReconciliationState,
    ReconciliationRowState,
)
from errors import BusinessError
from services.accounting_checks import balance_sheet_check
from commands.reconciliation_observations import read_business_check
from services.reconciliation_business import business_check_view, resolve_as_of_and_day
from services.observation_period import (
    evaluate_release_conditions,
    observation_view,
)

# 业务核对四态词表唯一入口在 enums.py（经 /api/enums 下发），这里只做别名引用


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
    "commands.month_end_read.read_bank_reconciliation_status",
    "commands.month_end_precheck.read_month_end_precheck",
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
    as_of, as_of_day = resolve_as_of_and_day(as_of_date)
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
        else read_business_check(db, account_id, as_of, as_of_day, period)
    )

    preview_core = month_end_preview
    month_end_error = None
    if preview_core is None:
        try:
            from commands.month_end_precheck import read_month_end_precheck
            preview_core = read_month_end_precheck(
                db, account_id, period, cutoff_date=as_of_day).preview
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
