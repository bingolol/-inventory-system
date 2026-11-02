from typing import TypeVar, Generic
from pydantic import BaseModel
from decimal import Decimal

T = TypeVar("T")


class ReportOverview(BaseModel):
    total_products: int
    total_stock_value: Decimal
    total_inventory_quantity: int
    positive_stock_count: int = 0
    negative_stock_count: int = 0
    today_purchase_count: int
    today_purchase_amount: Decimal
    today_sale_count: int
    today_sale_amount: Decimal
    low_stock_count: int


class PaginatedResponse(BaseModel, Generic[T]):
    total: int
    items: list[T]


class PersonalSummary(BaseModel):
    month_income: Decimal
    month_expense: Decimal
    month_balance: Decimal
    total_income: Decimal
    total_expense: Decimal
    total_balance: Decimal

def validate_cny_currency(value):
    """多币种未实现：只接受 CNY；外币输入必须明确 422，不静默忽略。"""
    if value and str(value).upper() != "CNY":
        raise ValueError("多币种暂未实现，仅支持 CNY")
    return value
