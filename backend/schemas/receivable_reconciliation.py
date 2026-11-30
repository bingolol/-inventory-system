"""应收核销执行与回退 Schema。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


class ReconciliationConfirmation(BaseModel):
    receipt_id: int = Field(..., gt=0)
    sale_order_id: Optional[int] = Field(None, gt=0)
    candidate_move_id: Optional[int] = Field(None, gt=0)
    amount: Decimal = Field(..., gt=0, max_digits=14, decimal_places=2)
    action: Literal["confirm"] = "confirm"
    confirmed_by: str = Field(..., min_length=1, max_length=50)
    confirmed_at: datetime = Field(...)
    evidence: str = Field(..., min_length=1, max_length=500)

    @model_validator(mode="after")
    def _target_required(self):
        if self.sale_order_id is None and self.candidate_move_id is None:
            raise ValueError("sale_order_id 或 candidate_move_id 至少填一个")
        return self


class ReceivableReconciliationApply(BaseModel):
    as_of: date = Field(...)
    plan_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    confirmations: list[ReconciliationConfirmation] = Field(..., min_length=1)


class ReceivableReconciliationRevert(BaseModel):
    record_ids: list[int] = Field(..., min_length=1)
    reason: str = Field(..., min_length=1, max_length=500)
    plan_hash: Optional[str] = Field(None, pattern=r"^[0-9a-f]{64}$")
