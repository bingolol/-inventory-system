from pydantic import BaseModel, Field, field_validator
from typing import Optional
from datetime import datetime

from .common import reject_blank_name


class SupplierBase(BaseModel):
    name: str = Field(..., max_length=100)
    contact: str = ""
    phone: str = ""
    address: str = ""
    notes: str = ""


class SupplierCreate(SupplierBase):
    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class SupplierUpdate(BaseModel):
    name: Optional[str] = None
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
    contact: str = ""
    phone: str = ""
    address: str = ""
    notes: str = ""


class CustomerCreate(CustomerBase):
    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        return reject_blank_name(value)


class CustomerUpdate(BaseModel):
    name: Optional[str] = None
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
