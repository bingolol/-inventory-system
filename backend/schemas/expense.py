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
    description: str = ""
    image_url: str = ""


class ExpenseCreate(ExpenseBase):
    """费用录入的输入契约（HTTP 与 MCP 共用）。

    `payment_status` 不在输入里：新建费用的付款状态由付款方式派生
    （垫付即已付、公司应付即未付），不接受调用方指定。放在输入里会让
    调用方填一个必填却无效的字段（#323 审查）。
    """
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
    """费用更新的输入契约：只接受不进凭证的字段。

    金额、类别、功能分类、业务日期都进了总账凭证，而凭证是不可变表，
    原地改台账会让台账与总账分家（账上出现「费用单 420、凭证 320」，
    试算平衡与利润表跟着错）。这类更正只能「冲红原费用 + 按正确值重新登记」。

    拦截放在契约层而不是命令层：`extra="forbid"` 让调用方在参数校验阶段就
    收到明确拒绝，不必等到查库之后；未知字段同样直接拒绝，不会被静默忽略。
    """

    description: Optional[str] = None
    image_url: Optional[str] = None
    currency: Optional[str] = Field(None, description="币种；仅支持 CNY")

    model_config = {"extra": "forbid"}

    @field_validator("currency")
    @classmethod
    def _currency_only_cny(cls, value):
        return validate_cny_currency(value)


# 进凭证的字段：出现在更新请求里就拒绝，并告诉调用方正确做法
EXPENSE_ACCOUNTING_FIELDS = {
    "amount": "金额",
    "category": "费用类别",
    "functional_category": "费用功能分类",
    "expense_date": "业务日期",
    "payment_method": "付款方式",
}


class ExpenseOut(ExpenseBase):
    """费用输出契约：比输入多出付款状态（由业务事实派生，只读）。"""
    payment_status: str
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
