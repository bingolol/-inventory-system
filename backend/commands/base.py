"""Command 基类 + Dispatcher — 命令模式基础设施

所有业务命令继承 Command，对应 Handler 继承 CommandHandler，
通过 @register 装饰器注册，dispatch 查表执行。

写命令的门卫顺序固定在 dispatch 一处：
查声明 → 开事务 → 重试判定 → 月结闸门 → 跑校验 → 执行业务 → 写审计 → 提交。
声明单的形状与校验见 commands/contract.py。
"""

import logging
from contextlib import nullcontext
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Dict, Optional, Type

from errors import BusinessError, ErrorCode

from .contract import assert_declared, write_audit
import commands.pre_commit_guard  # noqa: F401 - 导入即向 uow 注册提交前检查

_logger = logging.getLogger("inventory")

# 全局注册表：Command 类型 → Handler 类型
_registry: Dict[Type["Command"], Type["CommandHandler"]] = {}

# business_date_field 的显式「不受月结闸门管」声明。两类合法场景：
# 1. 本命令不产生业务日期（主数据/配置维护、周期状态操作自身、证据草稿流转）；
# 2. 命令带业务日期但闸门覆盖决策待专项评估——既有防线只收编、不静默扩面，
#    每个这样的命令都要在声明行写清理由，扩面时逐个改回真实日期声明。
# 未声明（保持 _UNDECLARED）的命令在派发时直接报错——业务日期是命令的必答项，
# 不答不放行，不存在「忘写就静默不受管」的第三态。
NO_BUSINESS_DATE = "__no_business_date__"
_UNDECLARED = "__undeclared__"


@dataclass
class Command(ABC):
    """命令基类（dataclass + ABC）

    子类必须用 @dataclass 装饰，新增字段须有默认值
    （dataclass 继承约束：基类无默认值字段之后不能再出现无默认值字段）。
    """

    account_id: int
    operator: str

    # 确认令牌：不可逆命令由确认闸拦下时返回，调用方带回来重试即放行。
    # 用 field(kw_only=True) 而不是普通默认值字段：子类还有一批无默认值的必填
    # 字段（order_type 等），普通默认值字段会触发「无默认值跟在有默认值之后」
    # 的 dataclass 约束；kw_only 让它只走关键字传参，不参与位置参数顺序。
    confirm_token: Optional[str] = field(default=None, kw_only=True)

    # 业务日期必答项，三种合法取值：
    # 1. 点号路径字符串（如 "expense.expense_date"）：日期藏在子对象里时不必为
    #    闸门改动 dataclass 结构；值须是 date/datetime，字符串日期（如退货的
    #    return_date）由期间判据 _as_date 统一解析。
    # 2. callable(cmd, db) -> date | datetime | str | None：日期要从已加载实体取
    #    或按命令内分支取时使用。多日期业务可返回日期元组，由同一闸门逐个校验。
    # 3. NO_BUSINESS_DATE：显式声明本命令不受月结闸门管（见常量处的两类说明），
    #    声明行必须带理由注释。
    # 用 ClassVar 声明，dataclass 不会把它当字段，也不受字段默认值顺序约束。
    business_date_field: ClassVar[Any] = _UNDECLARED
    period_closed_action: ClassVar[str] = "直接补录"
    write_lock_scope: ClassVar[Any] = None  # specific server-side context for first physical lock, never request input

    # 写命令声明单（commands/contract.py 的 CommandContract）：校验步骤、幂等键、
    # 审计回调。未声明的命令只能在 contract_baseline.LEGACY_COMMANDS 里；新命令
    # 缺声明在注册期就失败。用 ClassVar 声明，不进 dataclass 字段。
    contract: ClassVar[Any] = None

    def replay_if_already_applied(self, db: Any) -> Any:
        """若该命令此前已成功执行过（幂等键命中），返回首次结果；否则返回 None。

        由各命令按自己的真相源实现。派发器在月结闸门之前调用它，使
        「重试一笔已成功的写入」不会因为期间后来月结而被拦成 PERIOD_CLOSED
        ——幂等键承诺的是重试返回首次结果，不是重试报错。默认不实现（None），
        即不声明幂等键的命令在闸门前后行为完全不变。声明了幂等键的命令必须
        实现本钩子，两者在注册期双向校验（commands/contract.py）。
        """
        return None


class CommandHandler(ABC):
    """处理器基类"""

    @abstractmethod
    def handle(self, cmd: Command, db: Any) -> Any:
        """执行命令，返回结果"""
        ...


def register(cmd_type: Type[Command]):
    """类装饰器：将 Handler 注册到全局注册表

    注册即校验声明单：未声明契约、幂等键与重放钩子不成对、键路径写错字段，
    都在这里失败——编程错误不留给运行时。

    用法::

        @register(MyCommand)
        class MyHandler(CommandHandler):
            def handle(self, cmd, db): ...
    """

    def decorator(handler_cls: Type[CommandHandler]) -> Type[CommandHandler]:
        if cmd_type in _registry:
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"details": f"Command {cmd_type.__name__} already registered to {_registry[cmd_type].__name__}"}
            )
        assert_declared(cmd_type)
        _registry[cmd_type] = handler_cls
        return handler_cls

    return decorator


def _declared_business_date(cmd: Command, db: Any):
    """按声明取业务日期：点号路径逐层取，或调用 callable(cmd, db)。

    只取声明的来源，复合写入可显式返回多个日期，不从其他字段猜测。
    任一层缺失或 callable 返回 None 都返回 None（闸门跳过，缺值由命令
    自己的必填校验报）。
    """
    field = type(cmd).business_date_field
    if field is NO_BUSINESS_DATE:
        return None
    if callable(field):
        return field(cmd, db)
    value: Any = cmd
    for part in field.split("."):
        value = getattr(value, part, None)
        if value is None:
            return None
    return value


def _assert_period_open(cmd: Command, db: Any) -> None:
    """派发前的月结闸门：业务日期必答，答了才放行。

    判据只取 services.accounting_periods.is_period_closed（唯一真相源），
    这里不重复实现任何月结判断。NO_BUSINESS_DATE 的命令显式不受管；
    声明了但取值为 None 也不拦——缺值由各命令自己的必填校验报
    TRUTH_SOURCE_FIELD_MISSING，闸门不代替入参校验。
    """
    declared = getattr(type(cmd), "business_date_field", _UNDECLARED)
    if declared is _UNDECLARED:
        raise RuntimeError(
            f"{type(cmd).__name__} 未声明 business_date_field：业务日期是命令的必答项——"
            "写日期的字段路径、从实体取日期的 callable，或 NO_BUSINESS_DATE（显式不受月结管）"
        )
    if declared is NO_BUSINESS_DATE:
        return
    declared_value = _declared_business_date(cmd, db)
    if declared_value is None:
        return

    from services.accounting_periods import is_period_closed, period_label
    days = declared_value if isinstance(declared_value, tuple) else (declared_value,)
    for value in days:
        if value is None:
            continue
        try:
            label = period_label(value)
        except (TypeError, ValueError):
            # 日期解析失败不在闸门报错：闸门不代替各命令自己的入参校验，由它们报
            # TRUTH_SOURCE_FIELD_MISSING / VALIDATION_ERROR。这里放行是为了不让
            # 闸门成为一个新的、口径不同的入参校验点。
            continue
        if not is_period_closed(db, cmd.account_id, value):
            continue
        from .impact_runtime import command_frame_open_day
        if command_frame_open_day(db,cmd,value):
            continue
        raise BusinessError(
            code=ErrorCode.PERIOD_CLOSED,
            data={
                "period": label,
                "action": getattr(type(cmd), "period_closed_action", "直接补录"),
                "business_date": label,
                "command": type(cmd).__name__,
            },
        )


def _run_validation(cmd: Command, db: Any, contract) -> None:
    """按声明单的顺序跑校验；没有契约（存量命令）时跳过。

    校验在月结闸门之后、业务写入之前：期间已关比入参不合法更根本，先报闸门
    不会让用户改完入参再撞一次；校验全部通过才开始写库。
    """
    if contract is None:
        return
    for check in contract.validation:
        check.run(cmd, db)


def _required_confirmation(cmd: Command):
    """返回需要通过独立连接申请或消费的确认声明。"""
    from .confirmation import confirmation_template, is_auto_confirmed

    from ledger_authority import current_ledger_authority
    authority=current_ledger_authority()
    device=bool(authority and authority.session_kind=="mcp_device")
    declaration = confirmation_template(cmd)
    if declaration is None or (is_auto_confirmed() and not device):
        return None
    if not declaration.require_all_operators and cmd.operator != "ai" and not device:
        return None
    return declaration


def _assert_confirmed(cmd: Command, db: Any, declaration) -> str | None:
    """不可逆操作的确认闸：没确认就先落待确认记录并拦下。

    位置在月结闸门与校验之后、执行业务之前：先让入参和期间该报的错报完，
    再谈确认——否则用户会在一个本来就执行不了的操作上点确认。

    已确认的调用由调用方在命令上带 `confirm_token`；令牌必须与本次命令一致，
    防止「确认 A 却执行了 B」。

    令牌不是放行凭据，`approved_at` 才是：令牌会随工具返回回传给 AI（否则
    AI 无法带令牌重试），手握令牌不等于有人点过确认。只有前端确认端点写入的
    批准时间能让命令落地，AI 自己重复调用只会再拿到一次「待确认」。

    只拦 AI：系统就两个操作入口，人在网页上点「确认调整」「确认红冲」这个动作
    本身就是确认，再弹一次是让人确认自己的点击；AI 经 MCP 发起时没有人在按
    按钮，才需要把请求送到前端等人点。判据取命令上的 operator（MCP 一律注入
    'ai'），与 HTTP 中间件按 `X-Operator: ai` 判定的口径一致。
    """
    from .confirmation import (
        ConfirmationRequired, PendingCommand, TOKEN_TTL, new_token, pending_command_store, pending_summary,
        serialize_command, confirmation_target_stamp,
    )

    from ledger_identity import require_authorized_ledger

    scope = require_authorized_ledger(db, account_id=cmd.account_id, authority=None, write=False)
    uid = scope.ledger_uid
    # Server-side requestor identity, original session and restore generation;
    # none of these are accepted from command/operator input.
    payload = {
        **serialize_command(cmd), "_ledger_uid": uid,
        "_restore_epoch": scope.restore_epoch,
        "_lifecycle_revision": scope.lifecycle_revision,
        "_requestor_session_uid": scope.session_uid,
        "_requestor_session_kind": scope.session_kind,
        "_requestor_membership_generation": scope.membership_generation,
        "_requestor_user_id": scope.authenticated_user_id,
    }
    target_stamp = confirmation_target_stamp(db, cmd)
    if target_stamp is not None:
        payload["_confirmation_target_stamp"] = target_stamp
    token = getattr(cmd, "confirm_token", None)
    if declaration.reuse_exact_pending:
        proposed = PendingCommand(
            token=new_token(), command_name=type(cmd).__name__,
            summary=pending_summary(cmd, db, declaration), payload=payload,
            account_id=cmd.account_id, operator=getattr(cmd, "operator", "") or "",
        )
        record = pending_command_store.resolve_scoped(proposed, token or None)
        if record is None:
            return target_stamp  # 已按原快照和原操作者原子消费了已批准令牌。
        if record.approved:
            raise BusinessError(code=ErrorCode.CONFIRMATION_ALREADY_APPROVED)
        raise ConfirmationRequired(token=record.token, summary=record.summary,
                                   expires_at=record.created_at + TOKEN_TTL)

    if token:
        record = pending_command_store.get(token)
        if record is not None and record.payload.get("_ledger_uid") != uid:
            raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
        # 令牌要同时对得上命令、账本与参数：用户切了账本再重试，等于拿 A 账本的确认
        # 去放行 B 账本的同名命令；参数变了则是另一笔操作（确认的是 1 号卡改成
        # 2400，不能拿去改 2 号卡）。任一项对不上就不沿用该记录，按新操作重新排队。
        if (record is not None
                and record.command_name == type(cmd).__name__
                and record.account_id == cmd.account_id
                and record.payload == payload):
            if record.approved:
                # 令牌有效、就是这条命令、且用户已确认：消费掉，放行
                from .confirmation import require_live_approval
                require_live_approval(db.connection(), record)
                pending_command_store.remove(token)
                return target_stamp
            # 用户还没在前端点确认：沿用手上这张令牌再拦一次，不重复落记录，
            # 免得每次重试都在待确认清单里堆一条同名项。
            raise ConfirmationRequired(token=token, summary=record.summary,
                                       expires_at=record.created_at + TOKEN_TTL)

    fresh = new_token()
    record = PendingCommand(
        token=fresh,
        command_name=type(cmd).__name__,
        summary=pending_summary(cmd, db, declaration),
        payload=payload,
        account_id=cmd.account_id,
        operator=getattr(cmd, "operator", "") or "",
    )
    pending_command_store.put(record)
    raise ConfirmationRequired(token=record.token, summary=record.summary,
                               expires_at=record.created_at + TOKEN_TTL)



def _authorize_dispatch(cmd: Command, db: Any, *, write: bool) -> None:
    """One server-authenticated entry for every effective registered command.

    Only the actual workspace creation command lacks an existing ledger.
    Do not use a guessed account ID as admin authority.
    """
    from commands.account_commands import CreateAccount
    if type(cmd) is CreateAccount:
        from ledger_authority import require_authorized_workspace
        require_authorized_workspace(db, write=write, admin_only=True)
        return
    from commands.account_authority_commands import SetAccountLifecycle, RetireEmptyAccount
    if type(cmd) in (SetAccountLifecycle, RetireEmptyAccount):
        from ledger_authority import require_account_admin
        require_account_admin(db, account_id=cmd.account_id, write=write)
        return
    from ledger_authority import require_authorized_ledger
    require_authorized_ledger(db, account_id=cmd.account_id, authority=None, write=write,
                              check_write_intent=not write)

def dispatch(cmd: Command, db: Any) -> Any:
    """查找已注册的 Handler 并执行 handle()

    事务边界在这里：一次 dispatch 一个事务，成功提交、失败回滚，调用方不再
    自开 unit_of_work。复合写入在外层 unit_of_work 作用域内多次 dispatch 时，
    共用最外层提交点（uow 可重入）。

    门卫顺序：查声明 → 开事务 → 重试判定 → 月结闸门 → 跑校验 → 执行业务 →
    写审计 → 提交。重放早于闸门与校验（重试一笔已成功的写入不该因后来月结或
    入参校验变化被拒），审计在业务 flush 之后、commit 之前同事务落库。
    """
    cmd_type = type(cmd)
    handler_cls = _registry.get(cmd_type)
    if handler_cls is None:
        raise KeyError(
            f"No handler registered for command type: {cmd_type.__name__}"
        )
    contract = assert_declared(cmd_type)
    # Standalone command dispatch uses the same canonical event registrations as both hosts.
    from .runtime import initialize_business_runtime
    initialize_business_runtime()
    # 设置审计上下文（供 SQLAlchemy 事件监听器使用）
    from utils.audit import set_audit_context
    set_audit_context(db, account_id=cmd.account_id, operator=cmd.operator)
    from .confirmation import declaration_for, confirmation_target_stamp
    from uow import begin_immediate, in_unit_of_work, unit_of_work
    from .impact_runtime import (
        confirm_replay_probe, finish_impact_frame, prepare_impact_frame,
        reject_unregistered_child,
    )
    nested = in_unit_of_work()
    impact = contract.impact if contract is not None else None
    frame = None
    with unit_of_work(db):
        _authorize_dispatch(cmd, db, write=False)
        if impact is None:
            reject_unregistered_child(db, cmd)
        confirmation = _required_confirmation(cmd)
        approved_summary = None
        approved_target_stamp = None
        approval_granted = False
        if confirmation is not None:
            from domain.pre_commit_scope import IMPACT_FRAME_KEY
            parent_frame = db.info.get(IMPACT_FRAME_KEY)
            if parent_frame is not None:
                child = type(cmd).__name__; parent = type(parent_frame.cmd).__name__
                approved_composition = (parent == "CreateNoInvoiceSaleWithReceipt" and child in ("CreateNoInvoiceSale","CreateReceipt")) or (parent == "ReverseInvoice" and child in ("CancelOrder","ReverseExpense"))
                exact_count=dict(parent_frame.plan.required_child_counts).get(child)==1
                exact_refs=any(name==child for name,_ in parent_frame.plan.required_child_sources+parent_frame.plan.required_child_source_slots)
                if parent_frame.approval_granted and approved_composition and exact_count and (exact_refs or parent=="CreateNoInvoiceSaleWithReceipt"):
                    confirmation=None
                else:
                    raise BusinessError(code=ErrorCode.RULE_VIOLATION,data={"details":"该组合子操作没有覆盖于已批准的确切父业务，不能在事务内另行申请或自动批准"})
        # 待确认记录使用独立连接。先只读预检，确认通过后在写锁内按最新数据
        # 重做判定；确认只消费一次。无需确认的日期命令直接在写锁内检查。
        while True:
            # Approval remains a separate preflight, no SQLite write lock while
            # its independent durable record is pending. Registered contracts
            # need a truly read-only prior-result probe before any replay write.
            replay_probe = impact is not None and confirmation is not None
            prior = confirm_replay_probe(db, cmd, contract) if replay_probe else False
            if confirmation is None or prior:
                # All dispatched write commands share serialization and true
                # current authorization, even when they have no business date.
                lock_scope = type(cmd).write_lock_scope
                with (lock_scope(db) if lock_scope is not None else nullcontext()):
                    begin_immediate(db)
                    _authorize_dispatch(cmd, db, write=True)
            if impact is not None and (confirmation is None or prior):
                frame = prepare_impact_frame(db, cmd, impact, nested=nested)
                frame.approval_granted=approval_granted
            # 重试已成功的写入，即使期间后来月结仍返回原结果。
            replayed = cmd.replay_if_already_applied(db) if not replay_probe or prior else None
            if replayed is not None:
                write_audit(cmd, db, contract, replayed, replay=True)
                if frame is not None:
                    finish_impact_frame(db, frame, replayed, replay=True)
                return replayed
            if prior and frame is not None:
                # A real read-before-approval prior result disappeared under
                # lock; do not reinterpret it as authorization for a new write.
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                    data={"details": "已确认的原次结果无法重新核实"})
            _assert_period_open(cmd, db)
            _run_validation(cmd, db, contract)
            if confirmation is None:
                if approved_target_stamp is not None and confirmation_target_stamp(db, cmd) != approved_target_stamp:
                    raise BusinessError(code=ErrorCode.CONFIRMATION_SUMMARY_CHANGED, data={"state": "approved"})
                if approved_summary is not None and declaration_for(cmd).summary != approved_summary:
                    raise BusinessError(code=ErrorCode.CONFIRMATION_SUMMARY_CHANGED, data={"state": "approved"})
                break
            rendered = declaration_for(cmd)
            approved_target_stamp = _assert_confirmed(cmd, db, rendered)
            approval_granted = True
            if confirmation.reuse_exact_pending:
                approved_summary = rendered.summary
            confirmation = None

        result = handler_cls().handle(cmd, db)
        write_audit(cmd, db, contract, result)
        if frame is not None:
            finish_impact_frame(db, frame, result)
        return result


def get_registered_commands() -> Dict[Type[Command], Type[CommandHandler]]:
    """返回注册表浅拷贝（调试用）"""
    return dict(_registry)


def dispatch_safe(cmd: Command, db: Any, error_msg: str = "") -> Any:
    """执行 dispatch 并用 BusinessError 包装 ValueError

    消除 16 个路由中重复的 try/except ValueError 包装器。

    error_msg 缺省时用户可见面给语义化话术，异常原文走 inventory 日志通道
    留痕，不进响应（Error-AP1，R2b/C）；调用方传了 error_msg 则原样透出。
    """
    try:
        return dispatch(cmd, db)
    except ValueError as e:
        _logger.exception("dispatch_safe 包装异常: %s", e)
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": error_msg or "操作失败，请检查输入数据"},
        )
