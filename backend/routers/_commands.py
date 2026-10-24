"""仅需模型解析和命令分发的写入路由共用适配器。"""
from typing import Callable
from pydantic import BaseModel
from fastapi import Depends
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import Command, dispatch
from database import get_db
from uow import unit_of_work


def dispatch_endpoint(command_cls: type[Command], schema_cls: type[BaseModel]) -> Callable:
    """将明确输入模型放入命令data字段，统一管理账本、操作者和事务。"""
    def endpoint(data: schema_cls, account_id: int = Depends(get_account_id),
                 operator: str = Depends(get_operator), db: Session = Depends(get_db)) -> dict:
        """解析请求后在单一事务中执行已注册业务命令。"""
        with unit_of_work(db):
            return dispatch(command_cls(account_id=account_id, operator=operator, data=data), db)
    endpoint.__name__ = command_cls.__name__
    return endpoint
