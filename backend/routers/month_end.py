"""月结 API — POST /api/finance/month-close（执行）+ POST /api/finance/month-close/reopen（反月结）+ GET /api/finance/month-close/preview（只读预检）"""

from fastapi import APIRouter, Body, Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError, field_validator
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.month_end import MonthEndClose, ReopenPeriod
from commands.month_end_preview import preview_month_close
from services.finance_entry import build_month_end

router = APIRouter()


@router.post("/month-close")
def month_end_close(
    body: dict = Body(...),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    request = build_month_end(body)
    result = dispatch(MonthEndClose(
        account_id=account_id,
        operator=operator,
        period=request.period,
        force=request.force,
        require_confirm=request.require_confirm,
        reason=request.reason,
        expected_period_id=request.expected_period_id,
        expected_close_move_ids=request.expected_close_move_ids,
    ), db)
    return result


class MonthReopenBody(BaseModel):
    """反月结请求：属期格式与原因必填由命令契约校验，报错口径与命令层一致。"""
    period: str
    reason: str = ""


@router.post("/month-close/reopen")
def month_end_reopen(
    body: MonthReopenBody = Body(...),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    return dispatch(ReopenPeriod(
        account_id=account_id,
        operator=operator,
        period=body.period,
        reason=body.reason,
    ), db)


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


def _preview_query(period: str = Query(...)) -> MonthEndPreviewQuery:
    """标量 Query 包装：兼容 FastAPI 0.110（无 BaseModel Query 参数特性）与新版，保留 422 语义。"""
    try:
        return MonthEndPreviewQuery(period=period)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc


@router.get("/month-close/preview")
def month_end_close_preview(
    query: MonthEndPreviewQuery = Depends(_preview_query),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """月结预检（只读，P0-3）：不开写事务、不 dispatch 写命令、无写副作用。

    返回阻断项/资格待核/预计计提/预计损益结转/未结转项目/银行调节表，
    全部由 commands.month_end_preview.preview_month_close 纯读函数产出；
    正式执行（POST /month-close）重新校验一切前置，不信任过时的预检结果。
    """
    return preview_month_close(db, account_id, query.period)
