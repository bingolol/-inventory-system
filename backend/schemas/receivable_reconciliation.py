"""应收核销执行与回退 Schema。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from .common import CalendarDate


class ReconciliationConfirmation(BaseModel):
    receipt_id: int = Field(..., gt=0, description='收款单编号，取自核销方案或收款记录')
    sale_order_id: Optional[int] = Field(None, gt=0,
        description='核销目标销售单编号；与 candidate_move_id 至少填一个')
    candidate_move_id: Optional[int] = Field(None, gt=0,
        description='候选应收分录编号；与 sale_order_id 至少填一个')
    amount: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2,
        description='本次核销金额，必须大于 0')
    action: Literal["confirm"] = Field('confirm',
        description='固定为 confirm，表示逐笔确认核销')
    confirmed_by: str = Field(..., min_length=1, max_length=50,
        description='逐笔确认人姓名')
    confirmed_at: CalendarDate = Field(...,
        description='逐笔确认日期 YYYY-MM-DD；核销记录按这一天判定所属期间')
    evidence: str = Field(..., min_length=1, max_length=500,
        description='可回查的确认依据，不能只写「已确认」')

    @model_validator(mode="after")
    def _target_required(self):
        if self.sale_order_id is None and self.candidate_move_id is None:
            raise ValueError("sale_order_id 或 candidate_move_id 至少填一个")
        return self


class ReceivableReconciliationApply(BaseModel):
    as_of: date = Field(...)
    plan_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    confirmations: list[ReconciliationConfirmation] = Field(..., min_length=1,
        description='逐笔确认的核销明细，至少一条；系统不替用户确认')


class ReceivableReconciliationRevert(BaseModel):
    record_ids: list[int] = Field(..., min_length=1)
    reason: str = Field(..., min_length=1, max_length=500)
    plan_hash: Optional[str] = Field(None, pattern=r"^[0-9a-f]{64}$")
