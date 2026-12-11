"""界面上下文路由：前端写、MCP 读。

- POST /api/ui-context  前端在路由切换/期间变化时上报（按实例覆盖写）
- GET  /api/ui-context  读当前实例的上下文（调试与 MCP 复用同一入口）

这不是账务接口：写错、过期、缺失都不影响业务，读不到返回空。
"""

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

import ui_context
from instance_identity import get_runtime_identity

router = APIRouter()


class UiContextPayload(BaseModel):
    account_id: Optional[int] = Field(None, gt=0, description="当前账本 ID")
    route: str = Field("", max_length=300, description="当前路由路径")
    page_title: str = Field("", max_length=200, description="当前页面标题")
    period: str = Field("", max_length=20, description="当前期间（YYYY-MM 或 YYYY-QN）")


@router.post("")
def save_ui_context(payload: UiContextPayload):
    """前端上报界面状态：覆盖写本实例的那一行。"""
    identity = get_runtime_identity()
    saved = ui_context.save(
        identity["instance_id"],
        account_id=payload.account_id,
        route=payload.route,
        page_title=payload.page_title,
        period=payload.period,
    )
    return {"ok": True, "context": saved.to_dict()}


@router.get("")
def read_ui_context():
    """读本实例的界面状态；没有返回 available=False，不报错。"""
    identity = get_runtime_identity()
    context = ui_context.load(identity["instance_id"])
    return ui_context.describe(context)
