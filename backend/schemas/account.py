from pydantic import BaseModel, Field, ConfigDict, field_validator
from datetime import date, datetime

from enums import UrbanTaxRateTier, URBAN_TAX_RATE_TIER_PATTERN
from services.taxpayer_history import (INITIAL_IDENTITY_BASELINE_DATE,
                                       ensure_effective_date_not_future)


class AccountOut(BaseModel):
    id: int
    name: str
    type: str
    code: str
    taxpayer_type: str = Field(validation_alias="taxpayer_type_l3")
    urban_tax_rate_tier: str = Field(validation_alias="urban_tax_rate_tier_l3")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AccountUpdate(BaseModel):
    name: str
    taxpayer_type: str = None
    effective_date: date | None = None
    basis: str | None = None
    urban_tax_rate_tier: str | None = Field(default=None, pattern=URBAN_TAX_RATE_TIER_PATTERN)


class AccountCreate(BaseModel):
    name: str
    type: str
    code: str = ""
    taxpayer_type: str
    # L3 政策配置：创建期落库的初始档次，可在账本设置中修改；
    # 读取端（附加税计算）拿不到档次时报 TRUTH_SOURCE_FIELD_MISSING，不按 7% 现算。
    urban_tax_rate_tier: str = Field(pattern=URBAN_TAX_RATE_TIER_PATTERN)
    # L3 政策配置，不是 L1 外部事实；基线是 INITIAL_IDENTITY_BASELINE_DATE（早于此日的业务无身份依据）。
    # 默认取基线而非建账当天，否则新账本连一条早于建账日的历史业务都录不进去。
    initial_effective_date: date | None = Field(default_factory=lambda: INITIAL_IDENTITY_BASELINE_DATE)

    @field_validator("initial_effective_date")
    @classmethod
    def _initial_effective_date_not_future(cls, value):
        # 与 record_type_change/correct_identity_record 同一判定入口（服务侧早已
        # 拒未来生效日）；基线晚于今天会把整本账落进 before_baseline。
        if value is not None:
            ensure_effective_date_not_future(
                value, field_label="初始身份生效日期", action="建账")
        return value


class TaxpayerIdentityCorrectionCreate(BaseModel):
    effective_date: date
    taxpayer_type: str
    basis: str
