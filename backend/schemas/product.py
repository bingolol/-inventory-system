from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime
from decimal import Decimal

from errors import BusinessError, ErrorCode
from utils import normalize_business_key

from .common import reject_blank_name


def _normalize_sku(value):
    normalized = normalize_business_key(value)
    if not normalized:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "sku", "details": "商品编码(sku)不能为空"},
            ai_instruction="STOP_RETRYING. 商品编码在账本内必填且唯一，纯空格不是有效编码。",
        )
    return normalized



class ProductBase(BaseModel):
    name: str = Field(..., max_length=100)
    # SKU 同账本必填且唯一；Optional 只用于 Out 回显兼容，录入 schema 覆盖为必填。
    sku: str = Field(..., max_length=50)
    category: str = ""
    unit: str
    purchase_price: Decimal = Field(max_digits=12, decimal_places=2)
    sale_price: Decimal = Field(max_digits=12, decimal_places=2)
    min_stock: int
    track_inventory: bool
    description: str = ""


class ProductCreate(ProductBase):
    # 期初存货不从这里建（只写库存流水、不写凭证，会让账实不符）：>0 由命令层拒绝
    # 并指向期初余额的 items。字段保持必填——给默认 0 等于让入口缺值静默落猜值。
    initial_stock: int
    initial_stock_date: Optional[str] = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="兼容旧调用方保留；期初存货请用 POST /api/opening-balances 的 items")

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)

    @field_validator("sku")
    @classmethod
    def _sku_required(cls, value):
        return _normalize_sku(value)


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    sku: Optional[str] = None
    category: Optional[str] = None
    unit: Optional[str] = None
    purchase_price: Optional[Decimal] = None
    sale_price: Optional[Decimal] = None
    min_stock: Optional[int] = None
    track_inventory: Optional[bool] = None
    description: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)

    @field_validator("sku")
    @classmethod
    def _sku_not_blank(cls, value):
        return None if value is None else _normalize_sku(value)


class ProductOut(ProductBase):
    id: int
    created_at: datetime
    updated_at: datetime
    current_stock: Optional[int] = None

    model_config = {"from_attributes": True}
