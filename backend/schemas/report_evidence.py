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
    quarter: int = Field(..., ge=1, le=4, description='季度序号 1–4。')
    opening_amount: Money = Field(description='季初资产总额，按原件填写。')
    closing_amount: Money = Field(description='季末资产总额，按原件填写。')
    unit: Literal['元', '万元'] = Field(description='金额单位：元 / 万元，必须与原件一致。')
    source: str = Field(..., min_length=1, max_length=200,
        description='原件位置（文件名、页码或单元格），便于回查。')

    @model_validator(mode='after')
    def validate_amounts(self):
        """验证两端金额，缺季度由对照结果保留未知。"""
        check_unit_precision(self.unit, [self.opening_amount, self.closing_amount])
        return self


class IncomeTaxMetrics(StrictEvidenceInput):
    accrual_cumulative: Money | None = Field(None,
        description='累计计提所得税费用；原件没有就留空，不填 0。')
    prepaid_cumulative: Money | None = Field(None,
        description='累计预缴所得税额；原件没有就留空。')
    due_current: Money | None = Field(None,
        description='本期应补（退）所得税额；原件没有就留空。')
    paid_current: Money | None = Field(None,
        description='本期已缴所得税额；原件没有就留空。')
    unit: Literal['元', '万元'] = Field(description='金额单位：元 / 万元，必须与原件一致。')
    source: str = Field(..., min_length=1, max_length=200,
        description='原件位置（文件名、页码或单元格），便于回查。')

    @model_validator(mode='after')
    def validate_amounts(self):
        """四种税额分别记录，不用0补未知或互相替代。"""
        check_unit_precision(self.unit, [self.accrual_cumulative, self.prepaid_cumulative, self.due_current, self.paid_current])
        return self


class HistoricalValue(StrictEvidenceInput):
    statement: Literal['balance_sheet', 'income_statement', 'cash_flow_statement'] = Field(
        description='报表：balance_sheet=资产负债表 / income_statement=利润表 / cash_flow_statement=现金流量表。')
    line_no: int = Field(..., ge=1, le=53, description='原件行次（1–53），按报表行次填写。')
    column: Literal['end_amount', 'start_amount', 'period_amount', 'cumulative_amount', 'prior_amount'] = Field(
        description='金额列：end_amount=期末 / start_amount=期初 / period_amount=本期 / '
                    'cumulative_amount=本年累计 / prior_amount=上年同期。')
    amount: Decimal = Field(..., max_digits=20, decimal_places=6,
        description='原件该行该列金额；看不到就留空，不要推算。')
    unit: Literal['元', '万元'] = Field(description='金额单位：元 / 万元，必须与原件一致。')
    source: str = Field(..., min_length=1, max_length=200,
        description='原件位置（文件名、页码或单元格），便于回查。')

    @model_validator(mode='after')
    def validate_rmb_precision(self):
        """明确单位后最多到人民币分，不静默四舍五入外部事实。"""
        check_unit_precision(self.unit, [self.amount])
        return self


class ReviewReportEvidence(StrictEvidenceInput):
    version_id: int = Field(..., gt=0,
        description='固定报表版本编号，取自 get_report_version 或 save_report_version 返回的 id。')
    evidence_id: int = Field(..., gt=0,
        description='原件附件编号，取自 attach_report_evidence 返回的 id。')
    expected_revision: int = Field(..., ge=0,
        description='原件当前核对版本，取自 attach_report_evidence 或 get_report_version 返回的原件 revision；首次核对传 0。')
    taxpayer_name: str = Field(..., min_length=1, max_length=200,
        description='原件上的纳税人名称，逐字照抄。')
    taxpayer_id: str | None = Field(None, min_length=1, max_length=50,
        description='原件上的纳税人识别号；没有就留空，不要猜。')
    period_start: date = Field(description='原件所属期起始日。')
    period_end: date = Field(description='原件所属期截止日。')
    note: str = Field(..., min_length=1, max_length=2000,
        description='核对说明：看了哪份原件、核对了哪些项目。')
    values: list[HistoricalValue] = Field(default_factory=list, max_length=300,
        description='逐行核对的历史报表金额；只填原件上能看到的行。')
    asset_quarters: list[QuarterAssets] = Field(default_factory=list, max_length=4,
        description='年报季末资产数据；核对年报时按原件填写。')
    tax_metrics: IncomeTaxMetrics | None = Field(None,
        description='企业所得税四项金额；原件没有该表时留空。')
    receipt_no: str | None = Field(None, min_length=1, max_length=100,
        description='回执编号；仅报送回执或缴款凭证有。')
    occurred_on: date | None = Field(None,
        description='回执或缴款的实际发生日期。')
    outcome: Literal['success', 'failure'] | None = Field(None,
        description='回执结果：success=报送成功 / failure=报送失败；没有回执留空。')
    submission_kind: Literal['financial_report', 'income_tax'] | None = Field(None,
        description='报送类型：financial_report=财务报表 / income_tax=企业所得税。')
    tax_kind: Literal['income_tax', 'vat', 'surcharge', 'other'] | None = Field(None,
        description='税款类型：income_tax=企业所得税 / vat=增值税 / surcharge=附加税 / other=其他。')
    amount: Decimal | None = Field(None, ge=0, max_digits=20, decimal_places=6,
        description='凭证金额；与 amount_unit 成对填写，不猜单位。')
    amount_unit: Literal['元', '万元'] | None = Field(None,
        description='凭证金额单位：元 / 万元；与 amount 成对填写。')

    @model_validator(mode='after')
    def validate_payment_amount_unit(self):
        """金额和单位须成对明确提供，不静默猜测元或万元。"""
        if (self.amount is None) != (self.amount_unit is None):
            raise ValueError('凭证金额与单位须一并填写')
        if self.amount is not None:
            check_unit_precision(self.amount_unit, [self.amount])
        return self


class DeclareReportSubmission(StrictEvidenceInput):
    version_id: int = Field(..., gt=0,
        description='固定报表版本编号，取自 get_report_version 或 save_report_version 返回的 id。')
    submission_kind: Literal['financial_report', 'income_tax'] = Field(
        description='报送类型：financial_report=财务报表 / income_tax=企业所得税。')
    submitted_on: date = Field(description='用户声明的实际报送日期。')
    note: str = Field(..., min_length=1, max_length=2000,
        description='用户对报送情况的说明；不推定受理或缴款结果。')


class ArchiveRecordInput(StrictEvidenceInput):
    """归档证据只登记外部存储事实，不改变申报、缴款或入账状态。"""
    storage_location: str = Field(..., min_length=1, max_length=500, pattern=r'\S')
    archived_on: date
    verification_result: Literal['matched', 'mismatch']
    note: str = Field('', max_length=2000)


class EvidenceFileInput(StrictEvidenceInput):
    version_id: int = Field(..., gt=0,
        description='固定报表版本编号，取自 get_report_version 或 save_report_version 返回的 id。')
    file_path: str = Field(..., min_length=1, max_length=2000,
        description='用户明确指定的本机文件路径（PDF 或 .xls）；必须是用户给出的路径，不猜。')


class AttachReportEvidenceInput(EvidenceFileInput):
    kind: Literal['historical_report', 'submission_receipt', 'payment_receipt'] = Field(
        description='原件类型：historical_report=历史报表 / submission_receipt=报送回执 / '
                    'payment_receipt=缴款凭证。')


class ExportReportVersionInput(EvidenceFileInput):
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$',
        description='导出预检指纹，取自 preview_report_version_export 返回的 fingerprint；'
                    '过期后需重新预检，不得直接换指纹重试。')


def parse_evidence_input(schema: type[BaseModel], arguments: dict) -> BaseModel:
    """助手复用网页模型，拒绝未知字段和账本覆盖。"""
    try:
        return schema.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,
            data={'reason': '核对参数不完整或格式有误，请按工具说明补充明确字段、来源、期间及单位'})
