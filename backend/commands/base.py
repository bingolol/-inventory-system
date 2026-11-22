"""Command 基类 + Dispatcher — 命令模式基础设施

所有业务命令继承 Command，对应 Handler 继承 CommandHandler，
通过 @register 装饰器注册，dispatch 查表执行。
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, Optional, Type

from errors import BusinessError, ErrorCode

_logger = logging.getLogger("inventory")

# 全局注册表：Command 类型 → Handler 类型
_registry: Dict[Type["Command"], Type["CommandHandler"]] = {}


@dataclass
class Command(ABC):
    """命令基类（dataclass + ABC）

    子类必须用 @dataclass 装饰，新增字段须有默认值
    （dataclass 继承约束：基类无默认值字段之后不能再出现无默认值字段）。
    """

    account_id: int
    operator: str

    # 该命令写入的业务日期字段名（如 "expense_date"）；None 表示不声明，
    # 派发前不做月结拦截。声明了就必须是 dataclass 字段，且值为 date/datetime。
    # 用 ClassVar 声明，dataclass 不会把它当字段，也不受字段默认值顺序约束。
    # 支持点号路径（如 "expense.expense_date"）：日期藏在子对象里时不必为
    # 闸门改动 dataclass 结构。
    business_date_field: ClassVar[Optional[str]] = None

    def replay_if_already_applied(self, db: Any) -> Any:
        """若该命令此前已成功执行过（幂等键命中），返回首次结果；否则返回 None。

        由各命令按自己的真相源实现。派发器在月结闸门之前调用它，使
        「重试一笔已成功的写入」不会因为期间后来月结而被拦成 PERIOD_CLOSED
        ——幂等键承诺的是重试返回首次结果，不是重试报错。默认不实现（None），
        即不声明幂等键的命令在闸门前后行为完全不变。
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
        _registry[cmd_type] = handler_cls
        return handler_cls

    return decorator


def _declared_business_date(cmd: Command):
    """按 business_date_field 取值；点号分段逐层取，任一层缺失返回 None。

    只取声明的那一条路径，不反射推断、不猜同义字段（G-40 口径）。
    """
    field = getattr(type(cmd), "business_date_field", None)
    if not field:
        return None
    value: Any = cmd
    for part in field.split("."):
        value = getattr(value, part, None)
        if value is None:
            return None
    return value


def _assert_period_open(cmd: Command, db: Any) -> None:
    """派发前的月结闸门：只拦「已显式声明业务日期」的写命令。

    判据只取 services.accounting_periods.is_period_closed（唯一真相源），
    这里不重复实现任何月结判断。未声明 business_date_field 的命令不拦；
    声明了但取值为 None 也不拦——缺值由各命令自己的必填校验报
    TRUTH_SOURCE_FIELD_MISSING，闸门不代替入参校验。
    """
    if not getattr(type(cmd), "business_date_field", None):
        return
    value = _declared_business_date(cmd)
    if value is None:
        return

    from services.accounting_periods import is_period_closed, period_label
    try:
        label = period_label(value)
    except (TypeError, ValueError):
        # 日期解析失败不在闸门报错：闸门不代替各命令自己的入参校验，由它们报
        # TRUTH_SOURCE_FIELD_MISSING / VALIDATION_ERROR。这里放行是为了不让
        # 闸门成为一个新的、口径不同的入参校验点。
        return
    if not is_period_closed(db, cmd.account_id, value):
        return
    raise BusinessError(
        code=ErrorCode.PERIOD_CLOSED,
        data={
            "period": label,
            "action": "直接补录",
            "business_date": label,
            "command": type(cmd).__name__,
        },
    )


def dispatch(cmd: Command, db: Any) -> Any:
    """查找已注册的 Handler 并执行 handle()

    事务边界在这里：一次 dispatch 一个事务，成功提交、失败回滚，调用方不再
    自开 unit_of_work。复合写入在外层 unit_of_work 作用域内多次 dispatch 时，
    共用最外层提交点（uow 可重入）。
    """
    cmd_type = type(cmd)
    handler_cls = _registry.get(cmd_type)
    if handler_cls is None:
        raise KeyError(
            f"No handler registered for command type: {cmd_type.__name__}"
        )
    # 设置审计上下文（供 SQLAlchemy 事件监听器使用）
    from utils.audit import set_audit_context
    set_audit_context(db, account_id=cmd.account_id, operator=cmd.operator)
    from uow import unit_of_work
    with unit_of_work(db):
        # 幂等重放优先于月结闸门：重试一笔已成功的写入不该因为期间后来月结而报错。
        # 先短路再判闸门，闸门位置仍只在 dispatch 这一处，不后移到各 Handler。
        replayed = cmd.replay_if_already_applied(db)
        if replayed is not None:
            return replayed
        # 月结防线收在派发这一个 seam 上：HTTP、MCP、脚本都从这里过
        _assert_period_open(cmd, db)
        return handler_cls().handle(cmd, db)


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