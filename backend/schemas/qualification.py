"""小微资格期间事实 schema — 录入/展示/取数入口的接口形状

资产录入：值 + 单位（元/万元）必须成对显式传入，缺一即拒（G-40：不猜单位、
不把缺失顶成 0）；服务层按单位换算成元落库，并原样保留原表表述。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enums import (
    ASSET_INPUT_UNIT_VALUES,
    QualificationCaliber,
    QUALIFICATION_CALIBER_PATTERN,
    QUALIFICATION_STATUS_PATTERN,
)
from errors import BusinessError, ErrorCode

_UNITS_TEXT = "、".join(ASSET_INPUT_UNIT_VALUES)


def _check_asset_value_unit_pair(value, unit):
    """值 + 单位成对校验：只给值不给单位（或只给单位）都明确报错。"""
    if (value is None) != (unit is None):
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_ASSET_INPUT_INVALID,
            data={"details": f"资产金额与单位必须一并填写（单位合法值：{_UNITS_TEXT}）；"
                             f"当前值={value}，单位={unit!r}"},
        )


def _check_caliber_quarter_consistent(caliber: str, quarter) -> None:
    """年度汇算口径不带季度，季度预缴口径必须带季度 1-4。"""
    if caliber == QualificationCaliber.ANNUAL and quarter is not None:
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_FACT_INPUT_INVALID,
            data={"details": "年度汇算清缴口径（annual）不带季度，quarter 必须留空"},
        )
    if caliber == QualificationCaliber.PREPAYMENT and quarter is None:
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_FACT_INPUT_INVALID,
            data={"details": "季度预缴口径（prepayment）必须指定季度 quarter=1..4"},
        )


class QualificationFactCreate(BaseModel):
    """新增一条所属期资格事实行（同口径同所属期唯一，重复录入 409）"""
    caliber: str = Field(pattern=QUALIFICATION_CALIBER_PATTERN)
    year: int = Field(ge=1900, le=2999)
    quarter: int | None = Field(default=None, ge=1, le=4)
    employee_count: int | None = Field(default=None, ge=0)
    # 资产按原表口径录入：值 + 单位成对；落库由服务层换算成元
    asset_input_value: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=6)
    asset_input_unit: str | None = None
    # 原表资产原样表述（如「0.18万元」）；不传时服务层按 值+单位 组装
    asset_input_text: str | None = Field(default=None, max_length=50)
    industry_restricted: bool | None = None
    industry_source: str | None = Field(default=None, max_length=200)
    small_micro_declared: bool | None = None
    source_file: str | None = Field(default=None, max_length=200)
    source_location: str | None = Field(default=None, max_length=200)
    verify_status: str = Field(pattern=QUALIFICATION_STATUS_PATTERN)
    verify_note: str | None = None

    # 字段名写错不许被静默忽略：ignored 的未知字段会让「改了但没生效」看起来像成功
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _validate_pairs(self):
        _check_asset_value_unit_pair(self.asset_input_value, self.asset_input_unit)
        _check_caliber_quarter_consistent(self.caliber, self.quarter)
        return self


class QualificationFactUpdate(BaseModel):
    """整行更新（编辑表单提交全量字段；口径/年度/季度变更时重查唯一键）"""
    caliber: str = Field(pattern=QUALIFICATION_CALIBER_PATTERN)
    year: int = Field(ge=1900, le=2999)
    quarter: int | None = Field(default=None, ge=1, le=4)
    employee_count: int | None = Field(default=None, ge=0)
    asset_input_value: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=6)
    asset_input_unit: str | None = None
    asset_input_text: str | None = Field(default=None, max_length=50)
    industry_restricted: bool | None = None
    industry_source: str | None = Field(default=None, max_length=200)
    small_micro_declared: bool | None = None
    source_file: str | None = Field(default=None, max_length=200)
    source_location: str | None = Field(default=None, max_length=200)
    verify_status: str = Field(pattern=QUALIFICATION_STATUS_PATTERN)
    verify_note: str | None = None

    # 字段名写错不许被静默忽略：ignored 的未知字段会让「改了但没生效」看起来像成功
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _validate_pairs(self):
        _check_asset_value_unit_pair(self.asset_input_value, self.asset_input_unit)
        _check_caliber_quarter_consistent(self.caliber, self.quarter)
        return self


class QualificationFactOut(BaseModel):
    """资格事实行展示（asset_input_* 是录入凭据原样回显）"""
    id: int
    account_id: int
    caliber: str
    year: int
    quarter: int | None
    employee_count: int | None
    total_assets_yuan: Decimal | None
    asset_input_text: str | None
    asset_input_unit: str | None
    industry_restricted: bool | None
    industry_source: str | None
    small_micro_declared: bool | None
    source_file: str | None
    source_location: str | None
    verify_status: str
    verify_note: str | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class QualificationSourceOut(BaseModel):
    """适用事实行的来源引用（resolver sources 列表的元素形状）"""
    fact_id: int
    caliber: str
    year: int
    quarter: int | None
    source_file: str | None
    source_location: str | None
    verify_status: str


class QualificationAssessmentOut(BaseModel):
    """GET /api/accounts/{id}/qualification 的共用取数结果（resolver 结果原样序列化）"""
    status: str
    ref_date: str
    caliber: str
    employee_count: int | None
    total_assets: Decimal | None
    industry_restricted: bool | None
    small_micro_declared: bool | None
    reject_reason: str
    missing_fields: list[str]
    conflict_notes: list[str]
    sources: list[QualificationSourceOut]
