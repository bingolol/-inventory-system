from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime, date
from decimal import Decimal

from .common import PaginatedResponse, validate_cny_currency


# ── Expense ──

class ExpenseBase(BaseModel):
    category: str
    functional_category: str
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    expense_date: datetime
    payment_method: str
    payment_status: str
    description: str = ""
    image_url: str = ""


class ExpenseCreate(ExpenseBase):
    advancer_name: Optional[str] = Field(None, max_length=100)
    advance_date: Optional[date] = None
    currency: Optional[str] = Field(None, description="币种；仅支持 CNY")
    request_id: Optional[str] = Field(
        None, max_length=100,
        description="前端生成的幂等键；同账本唯一，重复提交返回首次结果")
    confirm_duplicate_expense_id: Optional[int] = Field(
        None,
        description="409 EXPENSE_DUPLICATE_SUSPECTED 的确认出口：回传提示中的 expense_id，"
                    "表示用户已确认这是另一笔同内容费用，允许跳过 60 秒窗口")

    @field_validator("currency")
    @classmethod
    def _currency_only_cny(cls, value):
        return validate_cny_currency(value)


class ExpenseUpdate(BaseModel):
    category: Optional[str] = None
    amount: Optional[Decimal] = None
    expense_date: Optional[str] = None
    payment_method: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    currency: Optional[str] = Field(None, description="币种；仅支持 CNY")

    @field_validator("currency")
    @classmethod
    def _currency_only_cny(cls, value):
        return validate_cny_currency(value)


class ExpenseOut(ExpenseBase):
    id: int
    account_id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class ExpenseListResponse(PaginatedResponse[dict]):
    """费用台账分页响应。

    amount_total 是整个筛选集（不含已冲红）的金额合计，不是当前页之和；
    前端不得再对 items 求和，否则会被默认 20 条的分页静默截断（#174）。
    items 保持本接口原有的行结构（含派生字段 has_invoice、amount 为数值），
    不套用 ExpenseOut，以免改动既有响应格式。
    """
    amount_total: Decimal = Decimal("0")
