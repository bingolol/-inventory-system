from __future__ import annotations

from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from enums import (
    ACCOUNT_KIND_INDIVIDUAL_BUSINESS,
    ACCOUNT_KIND_PATTERN,
    INDIVIDUAL_CONFIG_FIELD_LABELS,
    INCOME_TAX_METHOD_PATTERN,
    IncomeTaxMethod,
    URBAN_TAX_RATE_TIER_PATTERN,
    VAT_FILING_CYCLE_PATTERN,
    TAXPAYER_IDENTITY_CONFIRMATION_STATUS_PATTERN,
)
from errors import BusinessError, ErrorCode
from services.taxpayer_history import (INITIAL_IDENTITY_BASELINE_DATE,
                                       ensure_effective_date_not_future)


class AccountOut(BaseModel):
    id: int
    ledger_uid: str
    membership_generation: str | None = None
    membership_header_required: bool = False
    lifecycle_state: Literal["active", "disabled", "archived"]
    lifecycle_revision: int
    name: str
    type: str
    code: str
    taxpayer_type: str = Field(validation_alias="taxpayer_type_l3")
    urban_tax_rate_tier: str = Field(validation_alias="urban_tax_rate_tier_l3")
    income_tax_method: str | None = Field(default=None, validation_alias="income_tax_method_l3")
    vat_filing_cycle: str | None = Field(default=None, validation_alias="vat_filing_cycle_l3")
    # GT-D10：小型微利判定所需的两项法定条件；None＝未采集
    employee_count: int | None = Field(default=None, validation_alias="employee_count_l3", ge=0)
    total_assets: Decimal | None = Field(default=None, validation_alias="total_assets_l3", ge=0)
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AccountLifecycleChange(BaseModel):
    state: Literal["active", "disabled", "archived"]
    reason: str = Field(min_length=1, max_length=160)
    confirm_reenable: bool = False

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value):
        if not value.strip():
            raise ValueError("请填写停用或封存的实际原因")
        return value.strip()


class AccountRetirementRequest(BaseModel):
    confirm_retirement: Literal[True]
    reason: str = Field(min_length=1, max_length=160)

    @field_validator("confirm_retirement", mode="before")
    @classmethod
    def confirmed(cls, value):
        if value is not True:
            raise ValueError("永久注销空账须明确确认")
        return value

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value):
        if not value.strip():
            raise ValueError("请填写永久注销空账的实际原因")
        return value.strip()


class AccountUpdate(BaseModel):
    name: str
    taxpayer_type: str = None
    effective_date: date | None = None
    basis: str | None = None
    urban_tax_rate_tier: str | None = Field(default=None, pattern=URBAN_TAX_RATE_TIER_PATTERN)
    income_tax_method: str | None = Field(default=None, pattern=INCOME_TAX_METHOD_PATTERN)
    vat_filing_cycle: str | None = Field(default=None, pattern=VAT_FILING_CYCLE_PATTERN)
    # 小型微利判定条件：账本设置里补录；缺值不享受小微优惠（GT-D10）
    employee_count: int | None = Field(default=None, ge=0)
    total_assets: Decimal | None = Field(default=None, ge=0)


class AccountCreate(BaseModel):
    name: str
    type: str = Field(pattern=ACCOUNT_KIND_PATTERN)
    code: str = ""
    taxpayer_type: str
    # L3 政策配置：创建期落库的初始档次，可在账本设置中修改；
    # 读取端（附加税计算）拿不到档次时报 TRUTH_SOURCE_FIELD_MISSING，不按 7% 现算。
    urban_tax_rate_tier: str = Field(pattern=URBAN_TAX_RATE_TIER_PATTERN)
    # 个体工商户的经营所得征收方式：deemed(核定) / audit(查账) / unset(未定)。
    # 不填时落 unset（未定）——这是显式状态值，不是按「进货有没有票」推断征收方式。
    income_tax_method: str | None = Field(default=None, pattern=INCOME_TAX_METHOD_PATTERN)
    # 个体工商户的增值税申报周期：申报事实由经营者确认，缺值不猜。
    vat_filing_cycle: str | None = Field(default=None, pattern=VAT_FILING_CYCLE_PATTERN)
    # 小型微利两项法定条件：建账时按实际采集，未填则后续不享受小微优惠（GT-D10）
    employee_count: int | None = Field(default=None, ge=0)
    total_assets: Decimal | None = Field(default=None, ge=0)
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

    @model_validator(mode="after")
    def _individual_business_identity_fields(self):
        if self.type == ACCOUNT_KIND_INDIVIDUAL_BUSINESS:
            if self.vat_filing_cycle is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "个体工商户账本必须选择增值税申报周期（按月或按季）",
                          "missing_fields": ["vat_filing_cycle"]},
                )
            if self.income_tax_method is None:
                self.income_tax_method = IncomeTaxMethod.UNSET
            return self
        provided = [field for field in INDIVIDUAL_CONFIG_FIELD_LABELS
                    if getattr(self, field) is not None]
        if provided:
            labels = "、".join(INDIVIDUAL_CONFIG_FIELD_LABELS[field] for field in provided)
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{labels}只适用于个体工商户账本，公司/个人账本不写这项配置",
                      "fields": provided},
            )
        return self


class TaxpayerIdentityHistoryOut(BaseModel):
    """The existing nine public historical fields; the request binds its account."""

    model_config = ConfigDict(extra='forbid', strict=True)
    id: int = Field(gt=0)
    taxpayer_type: str
    effective_date: date | None
    effective_period: str
    basis: str
    confirmation_status: str = Field(pattern=TAXPAYER_IDENTITY_CONFIRMATION_STATUS_PATTERN)
    confirmed_at: datetime | None
    is_initial: bool
    superseded_by_id: int | None = Field(gt=0)


class TaxpayerIdentityCorrectionCreate(BaseModel):
    effective_date: date
    taxpayer_type: str
    basis: str


class TaxpayerIdentityConfirmCreate(BaseModel):
    basis: str = Field(min_length=1,description="真实核实依据，不以旧推断说明替代")
