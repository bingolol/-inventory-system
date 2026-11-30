"""原件核对的明确输入；候选不直接变成已确认结果。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from utils.price import ROUND_HALF_UP
from typing import Literal
try:
    from typing import Annotated
except ImportError:  # Python 3.8
    from typing_extensions import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator, ValidationError, field_validator
from errors import BusinessError, ErrorCode
from schemas.financial_report import FinancialReportSelection


class StrictEvidenceInput(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, str_strip_whitespace=True)

    @field_validator('period_start', 'period_end', 'occurred_on', 'submitted_on', 'archived_on', mode='before', check_fields=False)
    @classmethod
    def validate_explicit_dates(cls, value):
        """外部事实只接受明确日历日期，不把数字解释为时间戳。"""
        return FinancialReportSelection.validate_calendar_date(value) if value is not None else value


Money = Annotated[Decimal, Field(max_digits=20, decimal_places=6)]


def check_unit_precision(unit: str, amounts: list[Decimal | None]) -> None:
    """金额按明确单位换算后必须精确到分。"""
    for amount in amounts:
        if amount is not None:
            value = amount * (10000 if unit == '万元' else 1)
            if value != value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):
                raise ValueError('换算为元后须精确到分')


class QuarterAssets(StrictEvidenceInput):
    quarter: int = Field(..., ge=1, le=4)
    opening_amount: Money
    closing_amount: Money
    unit: Literal['元', '万元']
    source: str = Field(..., min_length=1, max_length=200)

    @model_validator(mode='after')
    def validate_amounts(self):
        """验证两端金额，缺季度由对照结果保留未知。"""
        check_unit_precision(self.unit, [self.opening_amount, self.closing_amount])
        return self


class IncomeTaxMetrics(StrictEvidenceInput):
    accrual_cumulative: Money | None = None
    prepaid_cumulative: Money | None = None
    due_current: Money | None = None
    paid_current: Money | None = None
    unit: Literal['元', '万元']
    source: str = Field(..., min_length=1, max_length=200)

    @model_validator(mode='after')
    def validate_amounts(self):
        """四种税额分别记录，不用0补未知或互相替代。"""
        check_unit_precision(self.unit, [self.accrual_cumulative, self.prepaid_cumulative, self.due_current, self.paid_current])
        return self


class HistoricalValue(StrictEvidenceInput):
    statement: Literal['balance_sheet', 'income_statement', 'cash_flow_statement']
    line_no: int = Field(..., ge=1, le=53)
    column: Literal['end_amount', 'start_amount', 'period_amount', 'cumulative_amount', 'prior_amount']
    amount: Decimal = Field(..., max_digits=20, decimal_places=6)
    unit: Literal['元', '万元']
    source: str = Field(..., min_length=1, max_length=200)

    @model_validator(mode='after')
    def validate_rmb_precision(self):
        """明确单位后最多到人民币分，不静默四舍五入外部事实。"""
        check_unit_precision(self.unit, [self.amount])
        return self


class ReviewReportEvidence(StrictEvidenceInput):
    version_id: int = Field(..., gt=0)
    evidence_id: int = Field(..., gt=0)
    expected_revision: int = Field(..., ge=0)
    taxpayer_name: str = Field(..., min_length=1, max_length=200)
    taxpayer_id: str | None = Field(None, min_length=1, max_length=50)
    period_start: date
    period_end: date
    note: str = Field(..., min_length=1, max_length=2000)
    values: list[HistoricalValue] = Field(default_factory=list, max_length=300)
    asset_quarters: list[QuarterAssets] = Field(default_factory=list, max_length=4)
    tax_metrics: IncomeTaxMetrics | None = None
    receipt_no: str | None = Field(None, min_length=1, max_length=100)
    occurred_on: date | None = None
    outcome: Literal['success', 'failure'] | None = None
    submission_kind: Literal['financial_report', 'income_tax'] | None = None
    tax_kind: Literal['income_tax', 'vat', 'surcharge', 'other'] | None = None
    amount: Decimal | None = Field(None, ge=0, max_digits=20, decimal_places=6)
    amount_unit: Literal['元', '万元'] | None = None

    @model_validator(mode='after')
    def validate_payment_amount_unit(self):
        """金额和单位须成对明确提供，不静默猜测元或万元。"""
        if (self.amount is None) != (self.amount_unit is None):
            raise ValueError('凭证金额与单位须一并填写')
        if self.amount is not None:
            check_unit_precision(self.amount_unit, [self.amount])
        return self


class DeclareReportSubmission(StrictEvidenceInput):
    version_id: int = Field(..., gt=0)
    submission_kind: Literal['financial_report', 'income_tax']
    submitted_on: date
    note: str = Field(..., min_length=1, max_length=2000)


class ArchiveRecordInput(StrictEvidenceInput):
    """归档证据只登记外部存储事实，不改变申报、缴款或入账状态。"""
    storage_location: str = Field(..., min_length=1, max_length=500, pattern=r'\S')
    archived_on: date
    verification_result: Literal['matched', 'mismatch']
    note: str = Field('', max_length=2000)


class EvidenceFileInput(StrictEvidenceInput):
    version_id: int = Field(..., gt=0)
    file_path: str = Field(..., min_length=1, max_length=2000)


class AttachReportEvidenceInput(EvidenceFileInput):
    kind: Literal['historical_report', 'submission_receipt', 'payment_receipt']


class ExportReportVersionInput(EvidenceFileInput):
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$')


def parse_evidence_input(schema: type[BaseModel], arguments: dict) -> BaseModel:
    """助手复用网页模型，拒绝未知字段和账本覆盖。"""
    try:
        return schema.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,
            data={'reason': '核对参数不完整或格式有误，请按工具说明补充明确字段、来源、期间及单位'})
