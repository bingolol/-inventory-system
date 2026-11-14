"""Tool dispatcher — 桥接 MCP tool 调用与 backend commands 层

职责:
1. 创建数据库 Session
2. 设置写权限 contextvar (与 WritePermissionMiddleware 等价)
3. 强制 operator='ai' 写入审计日志
4. 调用 commands.dispatch 执行业务命令
5. commit / rollback + 关闭 Session
6. BusinessError 透传为 MCP error, 不吞异常

三个入口, 工具函数只做入参转换与结果整形, 不再自己开会话:
- execute_command: 走 commands 层的写操作 (真相源单据一律走这里)
- run_write: 不走 commands 层的主数据写入 (商品/客户/供应商/银行账户),
  自带事务与写权限
- run_readonly: 只读查询, 不开写权限

铁律:
- 写操作只走 commands 层, 禁止 server 直接 UPDATE 真相源表
- operator 必须为 'ai' 以便审计追溯
- 异常不吞, 全部透传给 agent
"""
from typing import Any

import database
from database import _request_write_perm
from commands.base import dispatch
from errors import BusinessError, ErrorCode

# 「调用方没传 account_id」与「显式传 None」是两件事：前者要求已选账本，
# 后者是知识规则这类允许无账本的查询。用哨兵值区分，不靠真值判断。
_ACCOUNT_UNSET = object()


def _open_session():
    """在调用时解析会话工厂，不在导入期绑定。

    测试夹具会替换 database.SessionLocal 指向自己的隔离库；导入期绑定的名字
    会一直指向旧工厂，换库后仍写原来的库（G-52 同源问题）。
    """
    return database.SessionLocal()


def execute_command(cmd_cls, **kwargs) -> Any:
    """同步执行 Command 并返回结果。

    自动注入 account_id (从 account_context) 和 operator='ai'。
    kwargs 中若显式传 account_id / operator 则覆盖默认值。

    :param cmd_cls: Command 子类 (如 CreateOrder)
    :param kwargs: Command 字段值
    :return: handler.handle() 返回值
    :raises BusinessError: 业务校验失败时透传
    :raises Exception: 其他异常透传
    """
    from .account_context import require_account_id

    account_id = kwargs.pop("account_id", None) or require_account_id()
    operator = kwargs.pop("operator", "ai")

    cmd = cmd_cls(account_id=account_id, operator=operator, **kwargs)

    db = _open_session()
    # commit 后默认会 expire 所有 ORM 对象属性, 导致序列化时 __dict__ 为空
    # (agent 拿不到新建对象的 id)。这里关闭 expire_on_commit, 反正 db 在
    # finally 里 close, 不会泄漏。
    db.expire_on_commit = False
    token = _request_write_perm.set(True)
    try:
        result = dispatch(cmd, db)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        _request_write_perm.reset(token)
        db.close()


def run_write(fn, *args, expire_on_commit: bool = True, account_id=_ACCOUNT_UNSET,
              **kwargs) -> Any:
    """执行不走 commands 层的主数据写入, 自带事务与写权限。

    只给商品/客户/供应商/银行账户这类没有对应 Command 的主数据写入用;
    真相源单据一律走 execute_command。

    :param fn: 接收 (db, account_id) 作为前两个参数的函数
    :param expire_on_commit: 是否在 commit 后过期 ORM 对象属性。默认 True 与
        SQLAlchemy 默认一致; 调用方 commit 后还要序列化 ORM 对象时传 False
        (否则对象属性已过期, 序列化拿到空 dict)
    """
    from .account_context import require_account_id

    if account_id is _ACCOUNT_UNSET:
        account_id = require_account_id()
    db = _open_session()
    db.expire_on_commit = expire_on_commit
    token = _request_write_perm.set(True)
    try:
        result = fn(db, account_id, *args, **kwargs)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        _request_write_perm.reset(token)
        db.close()


def run_readonly(fn, *args, account_id=_ACCOUNT_UNSET, **kwargs) -> Any:
    """执行只读函数 (查询类), 不开写权限。

    :param fn: 接收 db 作为第一个参数的函数
    :param account_id: 不传则要求已选账本; 显式传 None 表示本次查询允许无账本
        (知识规则按 global 规则解析时就是这种形态)
    """
    from .account_context import require_account_id

    if account_id is _ACCOUNT_UNSET:
        account_id = require_account_id()
    db = _open_session()
    try:
        return fn(db, account_id, *args, **kwargs)
    finally:
        db.close()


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
