"""界面上下文路由：前端写、MCP 读。

- POST /api/ui-context  前端在路由切换/期间变化时上报（仅本人本次登录）
- GET  /api/ui-context  读本人当前已选账套的上下文（调试与 MCP 复用同一入口）

这不是账务接口：写错、过期、缺失都不影响业务，读不到返回空。
"""

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import ui_context
from account_dep import get_account_id
from database import get_db
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger
from uow import unit_of_work

router = APIRouter()


class UiContextPayload(BaseModel):
    account_id: Optional[int] = Field(None, gt=0, description="当前账本 ID")
    route: str = Field("", max_length=300, description="当前路由路径")
    page_title: str = Field("", max_length=200, description="当前页面标题")
    period: str = Field("", max_length=20, description="当前期间（YYYY-MM 或 YYYY-QN）")


@router.post("")
def save_ui_context(payload: UiContextPayload, db: Session = Depends(get_db),
                    account_id: int = Depends(get_account_id)):
    """仅在真实选定账本与实际写事务内保存本人当前页面。"""
    if payload.account_id != account_id:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    with unit_of_work(db):
        scope = require_authorized_ledger(db, account_id=account_id, write=True)
        saved = ui_context.save(db, scope, route=payload.route, page_title=payload.page_title,
                                period=payload.period)
    return {"ok": True, "context": saved.to_dict()}


@router.get("")
def read_ui_context(db: Session = Depends(get_db), account_id: int = Depends(get_account_id)):
    """读取本人当前已选账，没有页面提示时不猜。不初始化任何表。"""
    scope = require_authorized_ledger(db, account_id=account_id)
    return ui_context.describe(ui_context.load(db, scope))
