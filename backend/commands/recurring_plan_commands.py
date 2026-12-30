"""周期费用计划写命令 — 正式 Command/Handler + 事件留痕。

路由只负责取参、计算请求体指纹、开 unit_of_work 并 dispatch；业务判定仍由
recurring_expense_commands 的普通函数承担，命令层不复制判据。
"""

from utils.dataclass_compat import dataclass
from decimal import Decimal
from typing import Any, List, Optional

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import CommandContract, IdempotencyDecl, AuditRecord, ValidationCheck
from commands.impact_recurring_plan import RECURRING_PLAN_IMPACT
from commands.recurring_expense_commands import (
    PERIOD_STATE_LABELS,
    create_plan,
    link_plan_expense,
    mark_plan_period,
    unlink_plan_period,
)
from events import emit


@dataclass(kw_only=True)
class CreateRecurringPlan(Command):
    business_date_field = NO_BUSINESS_DATE  # 计划属期是 YYYY-MM 字符串而非业务日期，期间锁行为与接入命令层之前一致
    """登记周期费用计划。

    计划属期是 YYYY-MM 字符串而非业务日期，期间锁行为与接入命令层之前一致；
    补录费用的期间锁仍由 CreateExpense 自己负责。
    """

    contract = CommandContract(
        impact=RECURRING_PLAN_IMPACT,
        validation_waiver=(
            "计划登记校验（类别与功能分类合法值、属期格式与先后、金额性质）在 "
            "recurring_expense_commands.create_plan 里一次做完，且顺序排在重放判定"
            "之后；提到声明单上会让同一批判定在 dispatch 里先跑一遍。"),
        idempotency=IdempotencyDecl(
            key="request_id",
            source="客户端生成的请求号：同号同载荷返回首次计划，同号换载荷拒绝"),
        audit_waiver=(
            "本批只立契约与幂等；计划留痕走事件监听者（handlers.py 的 "
            "recurring_plan.created），不在 handler 内直写 log_op。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门：同号同载荷返回首次计划，同号换载荷拒绝
        （装配与 create_plan 共用 _plan_replay）。"""
        from commands.recurring_expense_commands import _plan_replay

        return _plan_replay(db, self.account_id, self.request_id, self.payload_fingerprint)

    category: str
    functional_category: str
    period_start: str
    period_end: Optional[str]
    amount_kind: str
    amount: Optional[Decimal]
    fact_source: str
    notes: str = ""
    request_id: Optional[str] = None
    payload_fingerprint: str


@register(CreateRecurringPlan)
class CreateRecurringPlanHandler(CommandHandler):
    def handle(self, cmd: CreateRecurringPlan, db) -> dict:
        result = create_plan(
            db, cmd.account_id, cmd.operator,
            category=cmd.category,
            functional_category=cmd.functional_category,
            period_start=cmd.period_start,
            period_end=cmd.period_end,
            amount_kind=cmd.amount_kind,
            amount=cmd.amount,
            fact_source=cmd.fact_source,
            notes=cmd.notes,
            request_id=cmd.request_id,
            payload_fingerprint=cmd.payload_fingerprint,
        )
        # 幂等重放返回首次结果，不产生新的事件日志：重试契约不因留痕而改变。
        if result.get("idempotent_replay"):
            return result
        import handlers  # noqa: F401  确保独立进程也注册日志事件订阅者
        emit("recurring_plan.created", db=db, account_id=cmd.account_id,
             operator=cmd.operator, entity_id=result["id"],
             log_detail=(f"登记周期费用计划：{cmd.category}／{cmd.functional_category}，"
                         f"{cmd.period_start} 起，金额性质 {cmd.amount_kind}，"
                         f"金额 {'-' if cmd.amount is None else cmd.amount}；"
                         f"依据：{cmd.fact_source}"))
        return result


@dataclass(kw_only=True)
class MarkRecurringPlanPeriod(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """逐月判定某属期：不适用 / 确认未发生。"""

    plan_id: int
    period: str
    state: str
    notes: str = ""
    contract = CommandContract(
        impact=RECURRING_PLAN_IMPACT,
        validation=(ValidationCheck("decision", lambda cmd, db: _validate_decision(cmd, db)),),
        audit=lambda cmd, db, result: (AuditRecord(
            operation="update", entity_type="recurring_expense_plan_period",
            entity_id=cmd.plan_id, detail=(f"逐月判定：计划 {cmd.plan_id} 属期 {cmd.period} → "
                f"{PERIOD_STATE_LABELS.get(cmd.state, cmd.state)}（{cmd.state}）；依据：{cmd.notes or '未填'}")),),
    )


def _validate_decision(cmd, db):
    from commands.recurring_expense_commands import check_plan_period_decision
    check_plan_period_decision(db, cmd.account_id, plan_id=cmd.plan_id, period=cmd.period, state=cmd.state)


@register(MarkRecurringPlanPeriod)
class MarkRecurringPlanPeriodHandler(CommandHandler):
    def handle(self, cmd: MarkRecurringPlanPeriod, db) -> dict:
        result = mark_plan_period(
            db, cmd.account_id, cmd.operator,
            plan_id=cmd.plan_id, period=cmd.period,
            state=cmd.state, notes=cmd.notes,
        )
        return result


@dataclass(kw_only=True)
class LinkRecurringPlanExpense(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """把一张已有费用单按原属期批量关联到周期费用计划（跨期补记的表态层）。

    不声明 business_date_field：本命令只写提醒元数据，不写费用/凭证/付款，
    已月结属期照常可关联。
    """

    contract = CommandContract(
        impact=RECURRING_PLAN_IMPACT,
        validation_waiver=(
            "关联校验（计划存在且未暂停、属期合法且不重复、整张费用单跨计划跨属期的"
            "有效分摊加本次金额等于费用单总额）在 link_plan_expense 里一次做完，且排在"
            "重放判定之后；提到声明单上会把同一批查询与 Σ 校验跑两遍。"),
        idempotency=IdempotencyDecl(
            key="request_id",
            source="客户端生成的请求号：同号且计划、费用单、各期金额集合与载荷指纹"
                   "全部一致才重放，任一不一致按请求号冲突拒绝"),
        audit_waiver=(
            "本批只立契约与幂等；关联留痕走事件监听者"
            "（recurring_plan_expense.linked），不在 handler 内直写 log_op。"),
    )

    plan_id: int
    expense_id: int
    items: List[dict]
    notes: str = ""
    request_id: Optional[str] = None
    payload_fingerprint: str

    def replay_if_already_applied(self, db: Any) -> Any:
        """幂等重放早于月结闸门与入参校验：同号同载荷返回首次关联结果。

        判定与装配在 link_replay（只读），与写路径共用同一份实现；
        写路径拿到 None 才继续校验与落库。
        """
        from commands.recurring_expense_commands import link_replay

        return link_replay(
            db, self.account_id,
            plan_id=self.plan_id, expense_id=self.expense_id,
            items=self.items, request_id=self.request_id,
            payload_fingerprint=self.payload_fingerprint,
        )


@register(LinkRecurringPlanExpense)
class LinkRecurringPlanExpenseHandler(CommandHandler):
    def handle(self, cmd: LinkRecurringPlanExpense, db) -> dict:
        result = link_plan_expense(
            db, cmd.account_id, cmd.operator,
            plan_id=cmd.plan_id, expense_id=cmd.expense_id,
            items=cmd.items, notes=cmd.notes,
            request_id=cmd.request_id,
            payload_fingerprint=cmd.payload_fingerprint,
        )
        # 幂等重放返回首次结果，不产生新的事件日志：重试契约不因留痕而改变。
        if result.get("idempotent_replay"):
            return result
        import handlers  # noqa: F401  确保独立进程也注册日志事件订阅者
        periods = "、".join(str(item.get("period")) for item in cmd.items)
        emit("recurring_plan_expense.linked", db=db, account_id=cmd.account_id,
             operator=cmd.operator, entity_id=cmd.plan_id,
             log_action="update",
             log_detail=(f"关联已有费用：计划 {cmd.plan_id} ← 费用单 {cmd.expense_id}，"
                         f"属期 {periods}；依据：{cmd.notes or '未填'}"))
        return result


@dataclass(kw_only=True)
class UnlinkRecurringPlanPeriod(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """撤销某属期的费用关联（软撤销留痕，重试返回 already_cancelled）。"""

    plan_id: int
    period: str
    notes: str = ""
    contract = CommandContract(
        impact=RECURRING_PLAN_IMPACT,
        validation=(ValidationCheck("unlink_target", lambda cmd, db: _validate_unlink(cmd, db)),),
        audit=lambda cmd, db, result: () if result.get("already_cancelled") else (AuditRecord(
            operation="update", entity_type="recurring_expense_plan_period", entity_id=cmd.plan_id,
            detail=(f"撤销费用关联：计划 {cmd.plan_id} 属期 {cmd.period}"
                    f"（原费用单 {result.get('expense_id')}）；依据：{cmd.notes or '未填'}")),),
    )


def _validate_unlink(cmd, db):
    from commands.recurring_expense_commands import require_unlinkable_period
    require_unlinkable_period(db, cmd.account_id, cmd.plan_id, cmd.period)


@register(UnlinkRecurringPlanPeriod)
class UnlinkRecurringPlanPeriodHandler(CommandHandler):
    def handle(self, cmd: UnlinkRecurringPlanPeriod, db) -> dict:
        result = unlink_plan_period(
            db, cmd.account_id, cmd.operator,
            plan_id=cmd.plan_id, period=cmd.period, notes=cmd.notes,
        )
        return result
