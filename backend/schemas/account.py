from pydantic import BaseModel, Field, ConfigDict
from datetime import date, datetime


class AccountOut(BaseModel):
    id: int
    name: str
    type: str
    code: str
    taxpayer_type: str = Field(validation_alias="taxpayer_type_l3")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AccountUpdate(BaseModel):
    name: str
    taxpayer_type: str = None
    effective_date: date | None = None
    basis: str | None = None


class AccountCreate(BaseModel):
    name: str
    type: str = "company"
    code: str = ""
    taxpayer_type: str = "small_scale"
    initial_effective_date: date | None = Field(default_factory=date.today)
