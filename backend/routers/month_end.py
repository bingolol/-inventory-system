"""月结 API — POST /api/finance/month-close（执行）+ GET /api/finance/month-close/preview（只读预检）"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id, get_operator
from uow import unit_of_work
from commands.base import dispatch
from commands.month_end import MonthEndClose
from commands.month_end_preview import preview_month_close

router = APIRouter()


class MonthEndCloseRequest(BaseModel):
    period: str  # YYYY-MM
    force: bool = False  # 强制重跑:冲红旧 period_close/year_close 凭证后重做
    # #168 未结转项目确认通道：True 时存在未结转项目会被阻断在"需确认"（409
    # MONTH_END_CONFIRM_REQUIRED），确认后重传 require_confirm=False 照常完成。
    # 默认 False 保持现有直连调用"提示不阻断"（提示项在响应 unclosed_projects）。
    require_confirm: bool = False

    @field_validator("period")
    @classmethod
    def validate_period(cls, v: str) -> str:
        import re
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", v):
            raise ValueError("period 格式必须为 YYYY-MM")
        return v


@router.post("/month-close")
def month_end_close(
    body: MonthEndCloseRequest,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    with unit_of_work(db):
        result = dispatch(MonthEndClose(
            account_id=account_id,
            operator=operator,
            period=body.period,
            force=body.force,
            require_confirm=body.require_confirm,
        ), db)
    return result


class MonthEndPreviewQuery(BaseModel):
    """GET 查询参数模型：period 校验复用 POST body 的同一 field_validator 模式。"""
    period: str  # YYYY-MM

    @field_validator("period")
    @classmethod
    def validate_period(cls, v: str) -> str:
        import re
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", v):
            raise ValueError("period 格式必须为 YYYY-MM")
        return v


@router.get("/month-close/preview")
def month_end_close_preview(
    query: Annotated[MonthEndPreviewQuery, Query()],
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """月结预检（只读，P0-3）：不进 unit_of_work、不 dispatch 写命令、无写副作用。

    返回阻断项/资格待核/预计计提/预计损益结转/未结转项目/银行调节表，
    全部由 commands.month_end_preview.preview_month_close 纯读函数产出；
    正式执行（POST /month-close）重新校验一切前置，不信任过时的预检结果。
    """
    return preview_month_close(db, account_id, query.period)
