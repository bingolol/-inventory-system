"""Tool dispatcher — 桥接 MCP tool 调用与 backend commands 层

职责:
1. 创建数据库 Session, 并在 finally 里关闭
2. 设置写权限 contextvar (与 WritePermissionMiddleware 等价)
3. 默认注入 operator='ai' 写入审计日志
4. 调用 commands.dispatch 执行业务命令
5. 事务边界: execute_command 交给 dispatch 自带的一命令一事务 (成功提交、失败回滚);
   run_commands / run_write 用 unit_of_work 自管共享事务 (作用域内 dispatch 沿用该提交点)
6. BusinessError 透传为 MCP error, 不吞异常

四个入口, 工具函数只做入参转换与结果整形, 不再自己开会话:
- execute_command: 走 commands 层的写操作 (真相源单据一律走这里)
- run_commands: 同上, 但一个事务里跑多条命令 (一次业务动作要写两个对象时用)
- run_write: 不走 commands 层的辅助写入与预检落盘 (收件草稿、无票单据/收款封装、
  开账基础资料、商品/客户/供应商单条建档), 自带事务与写权限
- run_readonly: 只读查询, 不开写权限

铁律:
- 真相源单据的写操作只走 commands 层, 禁止 server 直接 UPDATE 真相源表
- operator 必须为 'ai' 以便审计追溯
- 异常不吞, 全部透传给 agent
"""
import contextvars
from contextlib import contextmanager
from typing import Any

import database
from database import _request_write_perm
from commands.base import dispatch
from errors import BusinessError, ErrorCode
from ledger_authority import ledger_authority_scope
from ledger_identity import ledger_write_scope

# 「调用方没传 account_id」与「显式传 None」是两件事：前者要求已选账本，
# 后者是知识规则这类允许无账本的查询。用哨兵值区分，不靠真值判断。
_ACCOUNT_UNSET = object()

# 本轮调用携带的确认令牌（由 MCP server 在调用前设置）。
# 走 contextvar 而不是加参数：确认闸是命令层的横切关注点，工具本身不该
# 各自多一个「确认令牌」参数，否则每加一个不可逆工具都要记得加一次。
_confirm_token = contextvars.ContextVar("mcp_confirm_token", default=None)


@contextmanager
def confirmation_token(token):
    """在作用域内提供确认令牌；退出时恢复，避免串到下一次调用。"""
    reset = _confirm_token.set(token)
    try:
        yield
    finally:
        _confirm_token.reset(reset)


def has_presented_confirmation_token() -> bool:
    """Whether this SDK invocation presented a confirmation token.

    This is only a routing fact, never proof of approval. The command's
    existing confirmation gate remains the sole authority to consume it.
    """
    return bool(_confirm_token.get())


def _open_session():
    """在调用时解析会话工厂，不在导入期绑定。

    测试夹具会替换 database.SessionLocal 指向自己的隔离库；导入期绑定的名字
    会一直指向旧工厂，换库后仍写原来的库（G-52 同源问题）。
    """
    return database.SessionLocal()


def _build_command(cmd_cls, kwargs) -> Any:
    """按 MCP 口径组装命令：注入账本、操作者与确认令牌，不改调用方入参对象。"""
    from .account_context import require_account_id

    kwargs = dict(kwargs)
    account_id = kwargs.pop("account_id", None) or require_account_id()
    operator = kwargs.pop("operator", "ai")
    # 确认令牌来自本轮调用上下文；显式传参优先（便于单点测试）
    confirm_token = kwargs.pop("confirm_token", None) or _confirm_token.get()

    extra = {"confirm_token": confirm_token} if confirm_token else {}
    return cmd_cls(account_id=account_id, operator=operator, **extra, **kwargs)


def execute_command(cmd_cls, **kwargs) -> Any:
    """同步执行 Command 并返回结果。

    自动注入 account_id (从 account_context) 和 operator='ai'。
    kwargs 中若显式传 account_id / operator 则覆盖默认值。

    不可逆命令会在命令层被确认闸拦下（抛 ConfirmationRequired）。调用方拿到
    令牌后，把 `confirm_token` 作为关键字参数再调一次即可放行——这条路径对
    所有工具统一，工具本身不必各自处理确认。

    :param cmd_cls: Command 子类 (如 CreateOrder)
    :param kwargs: Command 字段值
    :return: handler.handle() 返回值
    :raises BusinessError: 业务校验失败时透传
    :raises ConfirmationRequired: 不可逆操作尚未确认
    :raises Exception: 其他异常透传
    """
    from .account_context import require_selected_authority

    cmd = _build_command(cmd_cls, kwargs)

    db = _open_session()
    # commit 后默认会 expire 所有 ORM 对象属性, 导致序列化时 __dict__ 为空
    # (agent 拿不到新建对象的 id)。这里关闭 expire_on_commit, 反正 db 在
    # finally 里 close, 不会泄漏。
    db.expire_on_commit = False
    token = _request_write_perm.set(True)
    try:
        # 事务由 dispatch 自带（一次 dispatch 一个事务，成功提交失败回滚），
        # 这里不再自管 commit/rollback。
        scope = require_selected_authority(db, cmd.account_id)
        with ledger_authority_scope(scope), ledger_write_scope((scope.account_id, scope.ledger_uid)):
            return dispatch(cmd, db)
    finally:
        _request_write_perm.reset(token)
        db.close()


def run_commands(fn, *, preview=None) -> Any:
    """在同一事务里按顺序派发多条命令：任一失败整笔回滚。

    适用于复合写入或可回滚的业务预演。默认的一命令一事务在这种工具里
    会留下半成品：前一条命令已经提交，后一条失败回滚，中间态（收件草稿这类
    过程物）就永远躺在库里，AI 重试还会再生成一条。放到一个事务里，过程物跟
    业务事实同生共死。

    事务可重入：作用域内 dispatch 沿用本处提交点，不会中途 commit。

    :param fn: 接收 step(cmd_cls, **kwargs) 的函数；step 的返回值即 handler 结果
    :param preview: 仅限无外部副作用的命令，在回滚前提取普通数据，禁止返回临时单号或数据库对象。
    :return: 正式结果或预演摘要
    """
    from .account_context import require_selected_authority

    db = _open_session()
    db.expire_on_commit = False
    token = _request_write_perm.set(True)
    try:
        from uow import command_batch_scope, unit_of_work

        def step(cmd_cls, **kwargs):
            cmd = _build_command(cmd_cls, kwargs)
            require_selected_authority(db, cmd.account_id)
            return dispatch(cmd, db)

        scope = require_selected_authority(db)
        with (ledger_authority_scope(scope), ledger_write_scope((scope.account_id, scope.ledger_uid)),
              unit_of_work(db), command_batch_scope(db)):
            if preview is None:
                return fn(step)
            with db.begin_nested() as trial:
                try:
                    from commands.impact_runtime import validate_preview_impact_frames
                    result = preview(fn(step))
                    validate_preview_impact_frames(db, trial)
                    return result
                finally:
                    trial.rollback()
    finally:
        _request_write_perm.reset(token)
        db.close()


def run_write(fn, *args, expire_on_commit: bool = True, account_id=_ACCOUNT_UNSET,
              **kwargs) -> Any:
    """执行不走 commands 层的辅助写入, 自带事务与写权限。

    用于没有对应 Command 的辅助写入与预检落盘 (收件草稿、无票单据/收款封装、
    开账基础资料、商品/客户/供应商单条建档); 真相源单据一律走 execute_command。

    :param fn: 接收 (db, account_id) 作为前两个参数的函数
    :param expire_on_commit: 是否在 commit 后过期 ORM 对象属性。默认 True 与
        SQLAlchemy 默认一致; 调用方 commit 后还要序列化 ORM 对象时传 False
        (否则对象属性已过期, 序列化拿到空 dict)
    """
    from .account_context import require_selected_authority

    db = _open_session()
    db.expire_on_commit = expire_on_commit
    token = _request_write_perm.set(True)
    try:
        from uow import unit_of_work
        wanted = None if account_id is _ACCOUNT_UNSET else account_id
        scope = require_selected_authority(db, wanted)
        with ledger_authority_scope(scope), ledger_write_scope((scope.account_id, scope.ledger_uid)), unit_of_work(db):
            return fn(db, scope.account_id, *args, **kwargs)
    finally:
        _request_write_perm.reset(token)
        db.close()


@contextmanager
def authorized_read_session(account_id=_ACCOUNT_UNSET):
    """已选账套的一次物理只读快照；仅明确公共查阅可传 None。"""
    from .account_context import require_selected_authority

    db = _open_session()
    try:
        if account_id is None:
            yield db, None
            return
        expected = None if account_id is _ACCOUNT_UNSET else account_id
        scope = require_selected_authority(db, expected, read_only=True)
        with ledger_authority_scope(scope), ledger_write_scope((scope.account_id, scope.ledger_uid)):
            yield db, scope.account_id
    finally:
        db.close()


def run_readonly(fn, *args, account_id=_ACCOUNT_UNSET, **kwargs) -> Any:
    """与 MCP 资源读共用既定身份及物理只读快照。"""
    with authorized_read_session(account_id) as (db, selected):
        return fn(db, selected, *args, **kwargs)


def format_business_error(err: BusinessError) -> dict:
    """将 BusinessError 格式化为 MCP error 返回结构。"""
    code = err.code or ErrorCode.VALIDATION_ERROR
    return {
        'code': code.value if hasattr(code, 'value') else str(code),
        'message': err.message,
        'action': err.action.value,
        'action_data': err.action_data,
        'data': err.data,
        'ai_instruction': err.ai_instruction,
    }
