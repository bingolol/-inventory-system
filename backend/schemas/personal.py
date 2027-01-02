from pydantic import BaseModel, Field, ConfigDict
from typing import Optional
from datetime import datetime
from decimal import Decimal

from enums import PERSONAL_TRANSACTION_TYPE_PATTERN


# ── Operation Log ──

class OperationLogOut(BaseModel):
    id: int
    operation: str
    entity_type: str
    entity_id: int
    detail: str
    # NULL = 这条日志没有登记操作人；读端不把它折成 'user'，由界面显示「操作人未登记」（#243）
    operator: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Personal Transaction (个人流水账) ──

class PersonalTransactionCreate(BaseModel):
    type: str = Field(..., pattern=PERSONAL_TRANSACTION_TYPE_PATTERN)
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    category: str = ""
    description: str = ""
    image_url: str = ""
    date: str = Field(..., description="交易日期 YYYY-MM-DD（BR-21必填）")


class PersonalTransactionUpdate(BaseModel):
    type: Optional[str] = None
    # 更新也按新建口径：方向由 type 指定，金额为正且精确到分，不能靠负支出表示收入。
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    category: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    date: Optional[str] = None


class PersonalTransactionOut(BaseModel):
    id: int
    type: str
    amount: Decimal = Field(validation_alias="amount_l1")
    category: str
    description: str
    image_url: str = ""
    date: datetime = Field(validation_alias="date_l1")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PersonalTransactionCreateOut(PersonalTransactionOut):
    """创建回执含真实原件归属；不改变历史列表及更新响应形状。"""
    account_id: int
