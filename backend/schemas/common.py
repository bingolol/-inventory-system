from __future__ import annotations

from typing import TypeVar, Generic, Optional
try:
    from typing import Annotated
except ImportError:  # Python 3.8
    from typing_extensions import Annotated
from pydantic import BaseModel, BeforeValidator
from decimal import Decimal

from errors import BusinessError, ErrorCode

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


def reject_blank_name(value):
    """主数据名称只拒绝全空白（strip 后为空），#309 发票号码空白拒绝的同款口径。

    只挂在 Create/Update 录入 schema 上：Out 继承 Base 的回显路径不能因
    存量空名变成 500。不改存储值（不 strip 落库）、不加 min_length 硬切。
    """
    if value is not None and not str(value).strip():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "名称不能为空"},
            ai_instruction="STOP_RETRYING. 请提供真实名称；纯空格不是有效名称。",
        )
    return value


def blank_to_none(value):
    """可选文本留空 = 未填，不按非法值判（#191：界面下拉未选时送空串）。"""
    return None if isinstance(value, str) and not value.strip() else value


# 资产类别入参：留空按「未填」放行，非空时由字段自己的枚举 pattern 判合法值
AssetCategoryInput = Annotated[Optional[str], BeforeValidator(blank_to_none)]
