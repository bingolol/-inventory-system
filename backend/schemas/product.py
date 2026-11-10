from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime
from decimal import Decimal

from .common import reject_blank_name


class ProductBase(BaseModel):
    name: str = Field(..., max_length=100)
    sku: Optional[str] = Field(default=None, max_length=50)
    category: str = ""
    unit: str
    purchase_price: Decimal = Field(max_digits=12, decimal_places=2)
    sale_price: Decimal = Field(max_digits=12, decimal_places=2)
    min_stock: int
    track_inventory: bool
    description: str = ""


class ProductCreate(ProductBase):
    initial_stock: int
    # BR-21：期初库存业务日期，initial_stock>0 时必填；禁止系统按当前时间兜底。
    initial_stock_date: Optional[str] = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="期初库存业务日期 YYYY-MM-DD（initial_stock>0 时必填）")

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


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


class ProductOut(ProductBase):
    id: int
    created_at: datetime
    updated_at: datetime
    current_stock: Optional[int] = None

    model_config = {"from_attributes": True}
