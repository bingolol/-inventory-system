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

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

import models
from enums import EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES, EntityType
from lineage import reads, writes
from errors import BusinessError, ErrorCode
from utils import Q2
from utils.price import ROUND_HALF_UP
from services.general_ledger_identity import get_existing_ledger_id
from services.posted_voucher_selection import posted_voucher_selection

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


def request_body_fingerprint(raw_body: bytes | str) -> str:
    """载荷 = 客户端提交的请求体原始字节，逐字节相同才算同一份请求。

    不做去空格、不去小数位、不重排字段：写法差异属于不同载荷，同号复用一律拒绝。
    调用方必须直接传入 HTTP 请求体字节；重试时原封不动复用第一次的请求体。
    """
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    return hashlib.sha256(raw_body).hexdigest()


def _plan_replay(db: Any, account_id: int, request_id: Optional[str],
                 payload_fingerprint: str) -> Optional[dict]:
    """周期计划幂等命中装配：同号同载荷返回首次记录并标记重放，同号换载荷拒绝；
    CreateRecurringPlan 的重放钩子与 create_plan 回退共用同一份实现。"""
    if request_id is None:
        return None
    existing = db.query(models.RecurringExpensePlan).filter(
        models.RecurringExpensePlan.account_id == account_id,
        models.RecurringExpensePlan.request_id == request_id,
    ).first()
    if existing is None:
        return None
    if existing.payload_fingerprint != payload_fingerprint:
        raise BusinessError(
            code=ErrorCode.EXPENSE_PLAN_REQUEST_ID_CONFLICT,
            data={"request_id": request_id,
                  "plan_id": existing.id},
        )
    replayed = plan_payload(existing)
    replayed["_idempotent"] = True
    replayed["idempotent_replay"] = True
    return replayed


def prepare_recurring_plan(db: Any, account_id: int, *, category: str,
                           functional_category: str, period_start: str,
                           period_end: Optional[str], amount_kind: str,
                           amount: Optional[Decimal], fact_source: str,
                           request_id: Optional[str], payload_fingerprint: str
                           ) -> tuple[Optional[dict], Optional[Decimal]]:
    """只读校验，供预演与正式登记共用；返回已存计划或新计划的入库金额。"""
    normalized_request_id = (request_id or "").strip() or None

    # 重放与冲突判定先于入参校验：重试一笔已成功的写入，不该因后来的校验变化
    # 被拒；同号换载荷也要在这里挡住，不被 422 掩盖成"字段不合法"。
    replay = _plan_replay(db, account_id, normalized_request_id, payload_fingerprint)
    if replay is not None:
        return replay, None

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
    return None, amount_value


@writes(models.RecurringExpensePlan.amount_l1)
def create_plan(db: Any, account_id: int, operator: str, *, category: str,
                functional_category: str, period_start: str,
                period_end: Optional[str], amount_kind: str,
                amount: Optional[Decimal], fact_source: str,
                notes: str = "", request_id: Optional[str] = None,
                payload_fingerprint: str) -> dict:
    """登记一条周期费用计划（只写计划表，不产生任何费用或凭证）。

    请求号由客户端生成、重试时复用：同号且载荷指纹相同则返回首次记录并
    标记幂等重放，同号换载荷拒绝。载荷指纹由调用方传入，HTTP 使用请求体
    原始字节，MCP 使用已解析的计划事实；不按类别或金额去重，合法多计划各用各的请求号。
    """
    normalized_request_id = (request_id or "").strip() or None
    replay, amount_value = prepare_recurring_plan(
        db, account_id, category=category, functional_category=functional_category,
        period_start=period_start, period_end=period_end, amount_kind=amount_kind,
        amount=amount, fact_source=fact_source, request_id=normalized_request_id,
        payload_fingerprint=payload_fingerprint,
    )
    if replay is not None:
        return replay

    row = models.RecurringExpensePlan(
        account_id=account_id, category=category,
        functional_category=functional_category,
        period_start=period_start, period_end=period_end,
        amount_kind=amount_kind, amount_l1=amount_value,
        fact_source=fact_source.strip(), is_active=True,
        notes=notes or "",
        request_id=normalized_request_id,
        created_by=(operator or "").strip() or None,
        payload_fingerprint=payload_fingerprint,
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


def _quantize_amount(value: Any, label: str) -> Decimal:
    """金额入参 → Q2 Decimal：非数值或 ≤0 都显式拒绝，不猜。"""
    try:
        value = Decimal(str(value))
    except Exception:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{label}必须是数值，收到：{value!r}"},
        )
    value = value.quantize(Q2, rounding=ROUND_HALF_UP)
    if value <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{label}必须大于 0，收到：{value}"},
        )
    return value


def _expense_voucher(db: Any, account_id: int, expense_id: Optional[int]) -> Optional[dict]:
    """只回显本账真实、唯一、已过账的费用原凭证；无确证则不显示凭证链接。"""
    if expense_id is None:
        return None
    expense = db.query(models.Expense).filter_by(
        account_id=account_id, id=expense_id, is_reversed=False,
    ).one_or_none()
    if expense is None:
        return None
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return None
    moves = db.scalars(posted_voucher_selection(ledger_id).filter_by(
        source_type=EntityType.EXPENSE.value, source_id=expense.id,
        is_reversal=False,
    ).limit(2)).all()
    if len(moves) != 1 or moves[0].move_type != EntityType.EXPENSE.value:
        return None
    move = moves[0]
    return {
        "id": move.id,
        "name": move.name,
        "date": move.date_l1.isoformat() if move.date_l1 else None,
    }


def _load_plan(db: Any, account_id: int, plan_id: int) -> models.RecurringExpensePlan:
    plan = db.query(models.RecurringExpensePlan).filter(
        models.RecurringExpensePlan.id == plan_id,
        models.RecurringExpensePlan.account_id == account_id,
    ).first()
    if plan is None:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "周期费用计划", "order_id": plan_id},
        )
    return plan


def _load_period_row(db: Any, account_id: int, plan_id: int,
                     period: str) -> Optional[models.RecurringExpensePlanPeriod]:
    return db.query(models.RecurringExpensePlanPeriod).filter(
        models.RecurringExpensePlanPeriod.account_id == account_id,
        models.RecurringExpensePlanPeriod.plan_id == plan_id,
        models.RecurringExpensePlanPeriod.period == period,
    ).first()


def link_replay(db: Any, account_id: int, *, plan_id: int, expense_id: int,
                items: list, request_id: Optional[str],
                payload_fingerprint: str) -> Optional[dict]:
    """关联的幂等判定与命中装配——只读，不写任何行。

    派发器的重放钩子与 link_plan_expense 共用这一份实现：钩子必须早于月结闸门与
    入参校验跑，所以它只能读；写路径在这里拿到结果后直接返回，不再往下走。
    同号换载荷抛请求号冲突（重放判定先于入参校验，不被 422 掩盖）。
    """
    normalized_request_id = (request_id or "").strip() or None
    if normalized_request_id is None:
        return None
    rows = db.query(models.RecurringExpensePlanPeriod).filter(
        models.RecurringExpensePlanPeriod.account_id == account_id,
        models.RecurringExpensePlanPeriod.request_id == normalized_request_id,
    ).all()
    if not rows:
        return None
    try:
        incoming = {str(item["period"]):
                    Decimal(str(item["amount"])).quantize(Q2, rounding=ROUND_HALF_UP)
                    for item in items}
    except Exception:
        incoming = None
    same_payload = (
        incoming is not None
        and all(row.plan_id == plan_id for row in rows)
        and all(row.expense_id == expense_id for row in rows)
        and all(row.payload_fingerprint == payload_fingerprint for row in rows)
        and {row.period: (None if row.amount_l1 is None
                          else Decimal(row.amount_l1).quantize(
                              Q2, rounding=ROUND_HALF_UP))
             for row in rows} == incoming
    )
    if not same_payload:
        raise BusinessError(
            code=ErrorCode.EXPENSE_PLAN_REQUEST_ID_CONFLICT,
            data={"request_id": normalized_request_id,
                  "plan_id": rows[0].plan_id},
        )
    ordered = sorted(rows, key=lambda row: row.period)
    replayed = link_payload(ordered)
    replayed["_idempotent"] = True
    replayed["idempotent_replay"] = True
    return replayed


@writes(models.RecurringExpensePlanPeriod.amount_l1)
def link_plan_expense(db: Any, account_id: int, operator: str, *, plan_id: int,
                      expense_id: int, items: list, notes: str = "",
                      request_id: Optional[str] = None,
                      payload_fingerprint: str) -> dict:
    """把一张已有费用单按原属期批量关联到周期费用计划（用户显式表态）。

    用途：跨期补记的一张合计费用单（如 2026-11-17 水电 1200 元覆盖 2025-12~
    2026-09 十个月）在原属期查不到，缺口提示会一直报未处理；用户按原属期逐期
    声明分摊金额后，缺口按原属期闭环。只写提醒元数据，不写费用/凭证/付款。

    幂等：判定与命中装配在 link_replay（派发器钩子与这里共用），
    重放与冲突判定先于入参校验，不被 422 掩盖。
    整张费用单跨计划、跨属期的有效分摊加本次金额必须等于费用单总额；
    已撤销关联不占额度，重关联只补回尚未落实的金额。
    """
    replay = link_replay(db, account_id, plan_id=plan_id, expense_id=expense_id,
                         items=items, request_id=request_id,
                         payload_fingerprint=payload_fingerprint)
    if replay is not None:
        return replay

    normalized_request_id = (request_id or "").strip() or None

    if not items:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "items 至少要有一个属期；没有属期就不要发起关联"},
        )
    plan = _load_plan(db, account_id, plan_id)
    if not plan.is_active:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"计划 {plan_id} 已暂停（is_active=False），不能关联费用"},
        )

    normalized = []
    seen_periods = set()
    for item in items:
        period = _validate_period(item.get("period") if isinstance(item, dict) else None,
                                  "属期")
        if period in seen_periods:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"属期 {period} 在 items 里出现多次；一个属期只允许一行"},
            )
        seen_periods.add(period)
        amount = _quantize_amount(item.get("amount") if isinstance(item, dict) else None,
                                  f"属期 {period} 的分摊金额")
        if not _plan_covers(plan, period):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"计划 {plan_id} 不覆盖属期 {period}，不能把费用关联到该属期"},
            )
        normalized.append((period, amount))

    expense = db.query(models.Expense).filter(
        models.Expense.id == expense_id,
        models.Expense.account_id == account_id,
    ).first()
    if expense is None:
        raise BusinessError(
            code=ErrorCode.EXPENSE_NOT_FOUND,
            data={"expense_id": expense_id},
        )
    if expense.category != plan.category:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用单 {expense_id} 类别是 {expense.category!r}，"
                             f"计划 {plan_id} 类别是 {plan.category!r}，类别不同不能关联"},
        )
    if expense.is_reversed:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"费用单 {expense_id} 已冲红，不能再被关联；先把冲红原因查清"},
        )
    if expense.amount_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "amount", "field_label": f"费用单 {expense_id} 的金额"},
        )

    total = sum((amount for _, amount in normalized), Decimal("0"))
    expense_total = Decimal(expense.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP)
    existing_rows = db.query(models.RecurringExpensePlanPeriod).filter(
        models.RecurringExpensePlanPeriod.account_id == account_id,
        models.RecurringExpensePlanPeriod.plan_id == plan_id,
        models.RecurringExpensePlanPeriod.period.in_([p for p, _ in normalized]),
    ).all()
    rows_by_period = {row.period: row for row in existing_rows}
    linked_other = sorted(
        row.period for row in existing_rows
        if row.state == STATE_EXPENSE_LINKED and row.cancelled_at is None
        and row.expense_id != expense_id)
    if linked_other:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"属期 {('、'.join(linked_other))} 已关联到别的费用单且未撤销；"
                             "先撤销原关联再关联新费用单"},
        )
    linked_same = sorted(
        row.period for row in existing_rows
        if row.state == STATE_EXPENSE_LINKED and row.cancelled_at is None
        and row.expense_id == expense_id)
    if linked_same:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"属期 {('、'.join(linked_same))} 已关联同一张费用单 {expense_id}；"
                             "如需改判定请先撤销原关联，重试请复用原请求号"},
        )

    # 分摊额度属于整张费用单，跨属期、跨计划共享；撤销行保留审计但不占额度。
    active_rows = db.query(models.RecurringExpensePlanPeriod).filter(
        models.RecurringExpensePlanPeriod.account_id == account_id,
        models.RecurringExpensePlanPeriod.expense_id == expense_id,
        models.RecurringExpensePlanPeriod.state == STATE_EXPENSE_LINKED,
        models.RecurringExpensePlanPeriod.cancelled_at.is_(None),
    ).all()
    active_total = Decimal("0")
    for row in active_rows:
        if row.amount_l1 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "amount", "field_label": f"属期 {row.period} 的分摊金额"},
            )
        active_total += Decimal(row.amount_l1)
    combined_total = active_total + total
    if combined_total != expense_total:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"有效分摊 {active_total} 加本次分摊 {total} 合计 {combined_total} "
                             f"必须与费用单 {expense_id} 总额 {expense_total} 精确相等；"
                             "请核对整单有效关联，调整时先撤销原关联，重试请复用原请求号"},
        )

    now = datetime.now()
    written = {}
    for period, amount in normalized:
        row = rows_by_period.get(period)
        if row is None:
            row = models.RecurringExpensePlanPeriod(
                account_id=account_id, plan_id=plan_id, period=period,
                state=STATE_EXPENSE_LINKED,
            )
            db.add(row)
        # not_applicable / missing 的旧判定被显式关联覆盖：关联是新的表态，直接改写
        row.state = STATE_EXPENSE_LINKED
        row.expense_id = expense_id
        row.amount_l1 = amount
        row.decided_by = operator
        row.decided_at = now
        row.notes = notes or ""
        row.request_id = normalized_request_id
        row.payload_fingerprint = payload_fingerprint
        # 复用已撤销行时清掉撤销标记：这是一次新的显式关联
        row.cancelled_by = None
        row.cancelled_at = None
        written[period] = row
    db.flush()

    ordered = [written[period] for period, _ in
               sorted(normalized, key=lambda pair: pair[0])]
    return link_payload(ordered)


def link_payload(rows: list) -> dict:
    """关联结果单条序列化：items 按属期升序，金额原样转 float，不填 0。"""
    return {
        "plan_id": rows[0].plan_id,
        "expense_id": rows[0].expense_id,
        "items": [{"period": row.period,
                   "amount": None if row.amount_l1 is None else float(row.amount_l1)}
                  for row in rows],
        "notes": rows[0].notes or "",
        "request_id": rows[0].request_id,
        "decided_by": rows[0].decided_by,
    }


def require_unlinkable_period(db, account_id, plan_id, period):
    _validate_period(period, "属期")
    row = _load_period_row(db, account_id, plan_id, period)
    if row is None:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "周期费用计划属期判定",
                  "order_id": plan_id, "details": f"属期 {period} 没有判定记录"},
        )
    if row.state != STATE_EXPENSE_LINKED:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"属期 {period} 当前状态是 {row.state}，不是已关联费用，"
                             "无可撤销的关联"},
        )
    return row


def unlink_plan_period(db: Any, account_id: int, operator: str, *, plan_id: int,
                       period: str, notes: str = "") -> dict:
    """撤销某属期的费用关联（软撤销留痕）。

    expense_id / amount_l1 / request_id 保留：撤销本身也是一次显式表态，
    原关联事实要可回查。已撤销的重复请求返回现有状态并标记 already_cancelled，
    重试不报错。
    """
    row = require_unlinkable_period(db, account_id, plan_id, period)
    if row.cancelled_at is not None:
        result = {
            "plan_id": plan_id,
            "period": period,
            "state": row.state,
            "expense_id": row.expense_id,
            "amount": None if row.amount_l1 is None else float(row.amount_l1),
            "cancelled_by": row.cancelled_by,
            "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
            "already_cancelled": True,
        }
        return result

    row.cancelled_by = operator
    row.cancelled_at = datetime.now()
    if (notes or "").strip():
        row.notes = notes
    db.flush()
    return {
        "plan_id": plan_id,
        "period": period,
        "state": row.state,
        "expense_id": row.expense_id,
        "amount": None if row.amount_l1 is None else float(row.amount_l1),
        "cancelled_by": row.cancelled_by,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
        "already_cancelled": False,
    }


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
        linked_expense_ids = {
            row.expense_id for row in marks.values()
            if row.state == STATE_EXPENSE_LINKED
            and row.cancelled_at is None
            and row.expense_id is not None
        }
        active_expense_ids = {
            row[0] for row in db.query(models.Expense.id).filter(
                models.Expense.account_id == account_id,
                models.Expense.id.in_(linked_expense_ids),
                models.Expense.is_reversed == False,
            ).all()
        } if linked_expense_ids else set()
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
        link_source = None
        invalid_explicit_link = False
        if mark is not None and mark.state == STATE_NOT_APPLICABLE:
            state = STATE_NOT_APPLICABLE
            expense_id = None
        elif mark is not None and mark.state == STATE_MISSING:
            state = STATE_MISSING
            expense_id = None
        elif (mark is not None and mark.state == STATE_EXPENSE_LINKED
              and mark.cancelled_at is None):
            if mark.expense_id in active_expense_ids:
                # 未撤销且费用仍有效的显式关联：按属期与分摊金额回显，不走自动检测
                state = STATE_EXPENSE_LINKED
                expense_id = mark.expense_id
                link_source = "explicit"
            else:
                # 费用冲红或删除后，原关联不再构成“已落实”；保留行供审计，读取时重新判断
                invalid_explicit_link = True
                expense_id = _expense_exists(db, account_id, plan, period)
                if expense_id is not None:
                    state = STATE_EXPENSE_LINKED
                    link_source = "auto"
                else:
                    state = "pending"
        else:
            # 无 mark 或关联已撤销：视同无判定，落到费用单自动检测
            expense_id = _expense_exists(db, account_id, plan, period)
            if expense_id is not None:
                state = STATE_EXPENSE_LINKED
                link_source = "auto"
            else:
                state = "pending"

        amount = None if plan.amount_l1 is None else float(plan.amount_l1)
        if state == STATE_EXPENSE_LINKED:
            impact = "本属期已有该类别费用，不缺漏"
            if link_source == "explicit":
                amount = None if mark.amount_l1 is None else float(mark.amount_l1)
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
        if state == "pending":
            if invalid_explicit_link:
                impact = ("原关联费用已冲红或不存在，不能继续算作已落实；"
                          "请核对费用事实后重新关联，避免重复补录")
            else:
                impact += ("如该月费用已随跨期补记（如 2026-11-17 水电合计单）入账，"
                           "可用『关联已有费用』按原属期关联，不重复补录")

        entry = {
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
        }
        if state == STATE_EXPENSE_LINKED:
            entry["link_source"] = link_source
            entry["voucher"] = _expense_voucher(db, account_id, expense_id)
            if link_source == "explicit":
                entry["linked_by"] = mark.decided_by
                entry["linked_at"] = (mark.decided_at.isoformat()
                                      if mark.decided_at else None)
                entry["cancellable"] = True
        items.append(entry)

    # 同月同类的多份计划可能自动命中同一笔费用；它只是线索，不是逐份核实。
    # 保留既有按类别识别的 state、月结和用户显式分摊，只补充需核实的只读说明。
    references = Counter(item["expense_id"] for item in items if item["expense_id"] is not None)
    needs_review = 0
    for item in items:
        if item.get("link_source") != "auto" or references[item["expense_id"]] < 2:
            continue
        needs_review += 1
        item["requires_review"] = True
        item["state_label"] = "同类费用待核对"
        item["impact"] = (
            f"多份计划指向同一张费用单 #{item['expense_id']}。这条只是按类别匹配，"
            "金额是计划数。先核对原单对应哪份计划，不要直接补记或当成已付。"
        )

    pending = [i for i in items if i["state"] == "pending"]
    note = ("只检查用户已登记的周期费用计划；没有计划就不猜该有什么支出。"
            "金额为估计的计划不会变成实付，也不进可抵扣进项。")
    if needs_review:
        note += f"另有 {needs_review} 份自动匹配的计划需核对，不计入未处理数。"
    return {
        "period": period,
        "items": items,
        "total": len(items),
        "pending_count": len(pending),
        "review_required_count": needs_review,
        "coverage_note": note,
    }


def check_plan_period_decision(db: Any, account_id: int, *, plan_id: int,
                               period: str, state: str) -> None:
    """属期判定的只读校验；预演不写表，正式提交仍在命令事务中重新核对。"""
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


def mark_plan_period(db: Any, account_id: int, operator: str, *, plan_id: int,
                     period: str, state: str, notes: str = "") -> dict:
    """用户显式判定某属期：不适用 / 确认未发生 / 已落实费用。

    这是用户对事实的表态，不是程序推断；同 (计划, 属期) 只保留一条，重复提交
    更新判定而不是新增。已落实必须给 expense_id 且该费用单属于本账本。
    """
    check_plan_period_decision(db, account_id, plan_id=plan_id, period=period, state=state)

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
        # 未落实两态不得残留关联痕迹（ck_recurring_plan_period_link_shape），
        # 请求号也要清：旧关联号残留会让后续重放的比对集合混入无关行
        row.amount_l1 = None
        row.request_id = None
        row.payload_fingerprint = None
        row.cancelled_by = None
        row.cancelled_at = None
    db.flush()
    return {
        "plan_id": plan_id,
        "period": period,
        "state": row.state,
        "state_label": PERIOD_STATE_LABELS.get(row.state, row.state),
        "decided_by": row.decided_by,
        "notes": row.notes or "",
    }
