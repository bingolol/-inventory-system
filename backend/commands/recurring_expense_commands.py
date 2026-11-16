"""周期费用计划 — 防漏录（第二批）

解决的问题：用户登记"房租每月 1300""水电约 120"这类**周期费用计划**后，系统在
某属期缺这笔费用时给出漏录提示。程序不猜"应该有什么支出"：没有计划就没有提示。

三条硬边界：
  1. 计划 ≠ 费用 ≠ 付款。计划只是一条用户声明，不自动生成费用单、凭证或银行流水；
     补录一律调用既有 CreateExpense 正式命令，付款另走真实付款事实。
  2. 估计金额不是实付。amount_kind=estimated 的计划金额只用于提示口径，
     永远不写成费用金额、不进凭证、不进可抵扣进项。
  3. 未知金额不填 0。amount_kind=unknown 时 amount_l1 必须为空（DB 约束兜底）。

逐月状态（RecurringExpensePlanPeriod）只记录用户的显式判定：
不适用 / 确认本月未发生 / 已落实费用。没有记录 = 尚未处理 = 漏录提示。

已月结属期的补录遵循既有期间锁与审计流程（CreateExpense 自己会拦），
本模块不自动解锁、不覆盖原凭证、不直接改数据库。
"""

import hashlib
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

import models
from enums import EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES
from lineage import reads, writes
from errors import BusinessError, ErrorCode
from utils import Q2
from utils.price import ROUND_HALF_UP

SOURCE_PLANS = "models.RecurringExpensePlan（用户登记的费用计划）"
SOURCE_PERIODS = "models.RecurringExpensePlanPeriod（逐月显式判定）"
SOURCE_EXPENSES = "models.Expense（实际费用单，未冲红）"

# 金额性质：唯一词汇，前端下拉与校验都从这里取
AMOUNT_KIND_CONFIRMED = "confirmed"
AMOUNT_KIND_ESTIMATED = "estimated"
AMOUNT_KIND_UNKNOWN = "unknown"
AMOUNT_KINDS = (AMOUNT_KIND_CONFIRMED, AMOUNT_KIND_ESTIMATED, AMOUNT_KIND_UNKNOWN)
AMOUNT_KIND_LABELS = {
    AMOUNT_KIND_CONFIRMED: "已确认金额",
    AMOUNT_KIND_ESTIMATED: "估计金额",
    AMOUNT_KIND_UNKNOWN: "金额未知",
}

STATE_NOT_APPLICABLE = "not_applicable"
STATE_MISSING = "missing"
STATE_EXPENSE_LINKED = "expense_linked"
PERIOD_STATES = (STATE_NOT_APPLICABLE, STATE_MISSING, STATE_EXPENSE_LINKED)
PERIOD_STATE_LABELS = {
    STATE_NOT_APPLICABLE: "本月不适用",
    STATE_MISSING: "本月确认未发生",
    STATE_EXPENSE_LINKED: "已落实费用",
}


def _period_ordinal(period: str) -> int:
    """YYYY-MM → 连续月序号，用于区间比较（跨年不跳）。"""
    year, month = period.split("-")
    return int(year) * 12 + int(month)


def _validate_period(value: str, label: str) -> str:
    import re

    if not isinstance(value, str) or not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", value):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{label}格式必须为 YYYY-MM，收到：{value!r}"},
        )
    return value


def _validate_amount(kind: str, amount: Optional[Decimal]) -> Optional[Decimal]:
    """金额性质与金额必须自洽：未知留空，已知必须有正金额，不填 0 顶替。"""
    if kind not in AMOUNT_KINDS:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"金额性质只能是 {'、'.join(AMOUNT_KINDS)}，收到：{kind!r}",
                  "legal_values": list(AMOUNT_KINDS)},
        )
    if kind == AMOUNT_KIND_UNKNOWN:
        if amount is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "金额未知时不得填金额；0 是金额值不是'不知道'"},
                ai_instruction="STOP_RETRYING. 金额未知就留空，不要填 0 或估算值。",
            )
        return None
    if amount is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "amount", "field_label": "计划金额"},
        )
    value = Decimal(amount).quantize(Q2, rounding=ROUND_HALF_UP)
    if value <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"计划金额必须大于 0，收到：{value}"},
        )
    return value


def _clean_text(value: Any) -> str:
    """载荷比对只看业务意图：文本统一去首尾空格，空值视作空串。"""
    return "" if value is None else str(value).strip()


def _amount_text(value: Any) -> Optional[str]:
    """120 与 120.00 是同一份载荷；转不成金额时原样留痕，不静默吞掉。"""
    if value is None:
        return None
    try:
        return str(Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)


def plan_payload_fingerprint(*, category: Any, functional_category: Any,
                             period_start: Any, period_end: Any,
                             amount_kind: Any, amount: Any,
                             fact_source: Any, notes: Any) -> str:
    """规范化全业务字段的 SHA-256：同一份请求的不同写法必须得到同一个值。

    只用于「同请求号是否同一载荷」的判定，不是去重手段——合法多计划靠不同
    请求号区分，不按类别或金额合并。
    """
    normalized = {
        "category": _clean_text(category),
        "functional_category": _clean_text(functional_category),
        "period_start": _clean_text(period_start),
        "period_end": _clean_text(period_end) or None,
        "amount_kind": _clean_text(amount_kind),
        "amount": _amount_text(amount),
        "fact_source": _clean_text(fact_source),
        "notes": _clean_text(notes),
    }
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@writes(models.RecurringExpensePlan.amount_l1)
def create_plan(db: Any, account_id: int, operator: str, *, category: str,
                functional_category: str, period_start: str,
                period_end: Optional[str], amount_kind: str,
                amount: Optional[Decimal], fact_source: str,
                notes: str = "", request_id: Optional[str] = None) -> dict:
    """登记一条周期费用计划（只写计划表，不产生任何费用或凭证）。

    请求号由客户端生成、重试时复用：同号同载荷返回首次记录并标记幂等重放，
    同号不同载荷拒绝。不按类别或金额去重，合法多计划各用各的请求号。
    """
    normalized_request_id = (request_id or "").strip() or None
    fingerprint = plan_payload_fingerprint(
        category=category, functional_category=functional_category,
        period_start=period_start, period_end=period_end,
        amount_kind=amount_kind, amount=amount,
        fact_source=fact_source, notes=notes,
    )

    # 重放与冲突判定先于入参校验：重试一笔已成功的写入，不该因后来的校验变化
    # 被拒；同号换载荷也要在这里挡住，不被 422 掩盖成"字段不合法"。
    if normalized_request_id is not None:
        existing = db.query(models.RecurringExpensePlan).filter(
            models.RecurringExpensePlan.account_id == account_id,
            models.RecurringExpensePlan.request_id == normalized_request_id,
        ).first()
        if existing is not None:
            if existing.payload_fingerprint != fingerprint:
                raise BusinessError(
                    code=ErrorCode.EXPENSE_PLAN_REQUEST_ID_CONFLICT,
                    data={"request_id": normalized_request_id,
                          "plan_id": existing.id},
                )
            replayed = plan_payload(existing)
            replayed["_idempotent"] = True
            replayed["idempotent_replay"] = True
            return replayed

    if category not in EXPENSE_CATEGORIES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用类别不在合法范围：{category!r}",
                  "legal_values": list(EXPENSE_CATEGORIES)},
        )
    if functional_category not in EXPENSE_FUNCTIONAL_CATEGORIES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"功能分类不在合法范围：{functional_category!r}",
                  "legal_values": list(EXPENSE_FUNCTIONAL_CATEGORIES)},
        )
    _validate_period(period_start, "计划开始属期")
    if period_end is not None:
        _validate_period(period_end, "计划结束属期")
        if _period_ordinal(period_end) < _period_ordinal(period_start):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "计划结束属期不能早于开始属期"},
            )
    amount_value = _validate_amount(amount_kind, amount)
    if not (fact_source or "").strip():
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "fact_source",
                  "field_label": "事实来源（谁在何时依据什么确定该计划）"},
        )

    row = models.RecurringExpensePlan(
        account_id=account_id, category=category,
        functional_category=functional_category,
        period_start=period_start, period_end=period_end,
        amount_kind=amount_kind, amount_l1=amount_value,
        fact_source=fact_source.strip(), is_active=True,
        notes=notes or "",
        request_id=normalized_request_id,
        created_by=(operator or "").strip() or None,
        payload_fingerprint=fingerprint,
    )
    db.add(row)
    db.flush()
    return plan_payload(row)


def plan_payload(row: models.RecurringExpensePlan) -> dict:
    """计划单条序列化：金额未知原样为 None，不填 0。"""
    return {
        "id": row.id,
        "category": row.category,
        "functional_category": row.functional_category,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "amount_kind": row.amount_kind,
        "amount_kind_label": AMOUNT_KIND_LABELS.get(row.amount_kind, row.amount_kind),
        "amount": None if row.amount_l1 is None else float(row.amount_l1),
        "fact_source": row.fact_source,
        "is_active": bool(row.is_active),
        "notes": row.notes or "",
        "request_id": row.request_id,
        "created_by": row.created_by,
    }


def _plan_covers(plan: models.RecurringExpensePlan, period: str) -> bool:
    """计划是否覆盖该属期：按计划自己的生效区间判断，不按当前配置追溯。"""
    if not plan.is_active:
        return False
    start = _period_ordinal(plan.period_start)
    current = _period_ordinal(period)
    if current < start:
        return False
    if plan.period_end is None:
        return True
    return current <= _period_ordinal(plan.period_end)


def _expense_exists(db: Any, account_id: int, plan: models.RecurringExpensePlan,
                    period: str) -> Optional[int]:
    """该属期是否已有同类别、未冲红的费用单：有则不提示漏录。

    判据只看费用单自己（类别 + 属期），不按金额比对——金额对不上是另一件事
    （用户可能这次多付或少付），不能因为金额不等就当没发生。
    """
    from utils.period import parse_period

    start, close_dt = parse_period(period)
    row = db.query(models.Expense.id).filter(
        models.Expense.account_id == account_id,
        models.Expense.category == plan.category,
        models.Expense.is_reversed == False,
        models.Expense.expense_date_l1 >= start,
        models.Expense.expense_date_l1 <= close_dt,
    ).order_by(models.Expense.id).first()
    return None if row is None else row[0]


@reads(models.RecurringExpensePlan.amount_l1)
def list_plan_gaps(db: Any, account_id: int, period: str) -> dict:
    """某属期的周期费用缺漏提示（只读，不写任何表）。

    返回 {"period", "items": [...], "total", "coverage_note"}。
    每条 item：plan_id / category / 金额性质 / 计划金额（未知为 None）/
    状态（pending 未处理 / missing 确认未发生 / not_applicable 不适用 / linked 已落实）/
    影响 / 处理入口。

    已月结属期照常列出：补录是否被允许由 CreateExpense 的期间锁回答，
    本函数不因为已月结就把提示吞掉。
    """
    _validate_period(period, "属期")
    try:
        plans = db.query(models.RecurringExpensePlan).filter(
            models.RecurringExpensePlan.account_id == account_id,
        ).order_by(models.RecurringExpensePlan.id).all()
        marks = {
            row.plan_id: row
            for row in db.query(models.RecurringExpensePlanPeriod).filter(
                models.RecurringExpensePlanPeriod.account_id == account_id,
                models.RecurringExpensePlanPeriod.period == period,
            ).all()
        }
    except SQLAlchemyError as error:
        raise BusinessError(
            code=ErrorCode.TODO_QUERY_FAILED,
            data={"details": f"周期费用计划读取失败，不能当作没有缺漏：{error}"},
        )

    items = []
    for plan in plans:
        if not _plan_covers(plan, period):
            continue
        mark = marks.get(plan.id)
        if mark is not None and mark.state == STATE_NOT_APPLICABLE:
            state = STATE_NOT_APPLICABLE
            expense_id = None
        elif mark is not None and mark.state == STATE_MISSING:
            state = STATE_MISSING
            expense_id = None
        else:
            expense_id = _expense_exists(db, account_id, plan, period)
            if expense_id is not None:
                state = STATE_EXPENSE_LINKED
            elif mark is not None and mark.state == STATE_EXPENSE_LINKED:
                # 记录说已落实但费用单查不到（可能被冲红）：如实报未落实，不沿用旧结论
                state = "pending"
            else:
                state = "pending"

        amount = None if plan.amount_l1 is None else float(plan.amount_l1)
        if state == STATE_EXPENSE_LINKED:
            impact = "本属期已有该类别费用，不缺漏"
        elif state == STATE_NOT_APPLICABLE:
            impact = "用户已判定本月不适用，不再提示"
        elif state == STATE_MISSING:
            impact = "用户已确认本月未发生，不再提示；这不是金额 0"
        elif plan.amount_kind == AMOUNT_KIND_ESTIMATED:
            impact = (f"计划为估计金额（约 {amount} 元）：仅供提醒，不是实付；"
                      "实际金额以真实费用与付款事实为准")
        elif plan.amount_kind == AMOUNT_KIND_UNKNOWN:
            impact = "计划金额未知：只提示该月应有这笔费用，金额以实际发生为准，不按 0 计"
        else:
            impact = f"计划为已确认金额 {amount} 元：本属期未见该类别费用，可能漏录"

        items.append({
            "plan_id": plan.id,
            "category": plan.category,
            "functional_category": plan.functional_category,
            "amount_kind": plan.amount_kind,
            "amount_kind_label": AMOUNT_KIND_LABELS.get(plan.amount_kind, plan.amount_kind),
            "amount": amount,
            "state": state,
            "state_label": PERIOD_STATE_LABELS.get(state, "未处理"),
            "expense_id": expense_id,
            "impact": impact,
            "route": "/expenses",
        })

    pending = [i for i in items if i["state"] == "pending"]
    return {
        "period": period,
        "items": items,
        "total": len(items),
        "pending_count": len(pending),
        "coverage_note": ("只检查用户已登记的周期费用计划；没有计划就不猜该有什么支出。"
                          "金额为估计的计划不会变成实付，也不进可抵扣进项。"),
    }


def mark_plan_period(db: Any, account_id: int, operator: str, *, plan_id: int,
                     period: str, state: str, notes: str = "") -> dict:
    """用户显式判定某属期：不适用 / 确认未发生 / 已落实费用。

    这是用户对事实的表态，不是程序推断；同 (计划, 属期) 只保留一条，重复提交
    更新判定而不是新增。已落实必须给 expense_id 且该费用单属于本账本。
    """
    _validate_period(period, "属期")
    if state not in (STATE_NOT_APPLICABLE, STATE_MISSING):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"本入口只接受 {STATE_NOT_APPLICABLE} / {STATE_MISSING}；"
                             "已落实费用由费用单自动判定，不需要手工标记",
                  "legal_values": [STATE_NOT_APPLICABLE, STATE_MISSING]},
        )
    plan = db.query(models.RecurringExpensePlan).filter(
        models.RecurringExpensePlan.id == plan_id,
        models.RecurringExpensePlan.account_id == account_id,
    ).first()
    if plan is None:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "周期费用计划", "order_id": plan_id},
        )
    if not _plan_covers(plan, period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"计划 {plan_id} 不覆盖属期 {period}，不能对该属期做判定"},
        )

    row = db.query(models.RecurringExpensePlanPeriod).filter(
        models.RecurringExpensePlanPeriod.account_id == account_id,
        models.RecurringExpensePlanPeriod.plan_id == plan_id,
        models.RecurringExpensePlanPeriod.period == period,
    ).first()
    if row is None:
        row = models.RecurringExpensePlanPeriod(
            account_id=account_id, plan_id=plan_id, period=period,
            state=state, expense_id=None, decided_by=operator,
            notes=notes or "",
        )
        db.add(row)
    else:
        row.state = state
        row.expense_id = None
        row.decided_by = operator
        row.decided_at = datetime.now()
        row.notes = notes or ""
    db.flush()
    return {
        "plan_id": plan_id,
        "period": period,
        "state": row.state,
        "state_label": PERIOD_STATE_LABELS.get(row.state, row.state),
        "decided_by": row.decided_by,
        "notes": row.notes or "",
    }
