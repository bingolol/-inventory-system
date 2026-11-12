from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime

from .common import reject_blank_name


class SupplierBase(BaseModel):
    name: str = Field(..., max_length=100)
    tax_id: str = Field(default="", max_length=50)
    contact: str = ""
    phone: str = ""
    address: str = ""
    notes: str = ""


class SupplierCreate(SupplierBase):
    # 名称不唯一；重名时先返回疑似重复，用户确认后带此标记重试。
    # 必填、无默认：请求必须显式表态，缺字段由 422 挡回，不替调用方猜“未确认”。
    confirm_duplicate_name: bool = Field(..., description="是否已确认重名创建")

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class SupplierUpdate(BaseModel):
    name: Optional[str] = None
    tax_id: Optional[str] = None
    contact: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class SupplierOut(SupplierBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class CustomerBase(BaseModel):
    name: str = Field(..., max_length=100)
    tax_id: str = Field(default="", max_length=50)
    contact: str = ""
    phone: str = ""
    address: str = ""
    notes: str = ""


class CustomerCreate(CustomerBase):
    # 名称不唯一；重名时先返回疑似重复，用户确认后带此标记重试。
    # 必填、无默认：请求必须显式表态，缺字段由 422 挡回，不替调用方猜“未确认”。
    confirm_duplicate_name: bool = Field(..., description="是否已确认重名创建")

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class CustomerUpdate(BaseModel):
    name: Optional[str] = None
    tax_id: Optional[str] = None
    contact: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class CustomerOut(CustomerBase):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}
