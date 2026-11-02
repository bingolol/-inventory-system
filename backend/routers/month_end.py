"""月结 API — POST /api/finance/month-close"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id, get_operator
from uow import unit_of_work
from commands.base import dispatch
from commands.month_end import MonthEndClose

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
