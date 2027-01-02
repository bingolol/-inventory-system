"""仅需模型解析和命令分发的写入路由共用适配器。"""
from contextlib import contextmanager
from typing import Callable, Type
from pydantic import BaseModel
from fastapi import Depends
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import Command, dispatch
from database import get_db
from uow import command_batch_scope, unit_of_work


def dispatch_endpoint(command_cls: Type[Command], schema_cls: Type[BaseModel]) -> Callable:
    """将明确输入模型放入命令data字段，统一管理账本、操作者。

    事务由 dispatch 自带（一次 dispatch 一个事务），这里不再开事务。"""
    def endpoint(data: schema_cls, account_id: int = Depends(get_account_id),
                 operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
        """解析请求后执行已注册业务命令。"""
        return dispatch(command_cls(account_id=account_id, operator=operator, data=data), db)
    endpoint.__name__ = command_cls.__name__
    return endpoint


def write_transaction(db: Session):
    """复合写入端点的显式事务作用域：一次事务内多次派发，或尚未命令化的写入。

    单命令写端点不需要它——dispatch 自带事务。这里只包住「多个写动作必须
    同生共死」的编排，可重入（作用域内 dispatch 不会另开提交点）。
    实现即 unit_of_work：路由侧不再直接引用 uow，统一从本模块取这个名字。
    """
    return unit_of_work(db)


@contextmanager
def write_command_batch(db: Session):
    """纯命令派发的运输层复合写入；共用同一原子提交点及实际影响观察。

    裸 UOW 不能给无父命令提供写入许可。复用已有正式批范围，批内每个
    dispatch 仍须真实选账、校验、写范围和回执核验；批间未归属写入一律拒绝。
    不能用于直接写 ORM/SQL 的路由。
    """
    with unit_of_work(db), command_batch_scope(db):
        yield db
