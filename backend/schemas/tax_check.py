"""软件与助手共用税务核对参数和结果；未填写与明确0分别保留。"""
from __future__ import annotations

from decimal import Decimal
from typing import Literal
try:
    from typing import Annotated
except ImportError:  # Python 3.8
    from typing_extensions import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from errors import BusinessError, ErrorCode, legal_values_text
from enums import INVOICE_DIRECTION_VALUES

Amount = Annotated[Decimal, Field(max_digits=16, decimal_places=2, allow_inf_nan=False)]


class TaxCheckInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    period: str = Field(pattern=r'^[1-9][0-9]{3}-(0[1-9]|1[0-2])$', description='核对月份，格式YYYY-MM。每项结果另列实际取数期间')
    sales: Amount | None = Field(None, description='与结果所列发票口径对应的外部销售额；未知不填，确认无金额填0')
    output_vat: Amount | None = Field(
        None,
        description='外部销项税额。一般纳税人填申报表销项税额；小规模填专票票面销项税额'
                    '（普票与无票销售不进核对基数）。两种身份同一字段，按身份段各自取数')
    input_vat: Amount | None = Field(None, description='外部进项税额')
    unpaid_vat: Amount | None = Field(None, description='外部月末未交增值税余额，非本期应补税额')
    income_tax: Amount | None = Field(None, description='外部本月所得税费用，非累计所得税、已预缴或应补税额')
    vat_payable_l1: Amount | None = Field(None, description='外部附加税计税依据，与本月转出未交增值税口径核对')
    surcharge: Amount | None = Field(None, description='外部本月税金及附加')
    gross_profit: Amount | None = Field(None, description='外部本月利润总额，非本年累计金额')


def parse_tax_check_input(arguments: dict) -> TaxCheckInput:
    try:
        return TaxCheckInput.model_validate(arguments)
    except ValidationError as error:
        raise BusinessError(code=ErrorCode.TAX_CHECK_PARAMETERS_INVALID,
            data={'fields': [str(item['loc'][0]) for item in error.errors()]}) from error


class TaxCheckItem(BaseModel):
    key: str
    name: str
    book: float | None = Field(description='旧数值兼容字段；精确金额请使用book_exact')
    declared: float | None = Field(description='旧数值兼容字段；精确金额请使用declared_exact')
    diff: float | None = Field(description='旧数值兼容字段；精确金额请使用diff_exact')
    book_exact: str | None = Field(description='精确系统金额，展示及金额运算以此文本为准')
    declared_exact: str | None = Field(description='精确外部金额，展示及金额运算以此文本为准')
    diff_exact: str | None = Field(description='精确差额，外部金额减系统金额')
    passed: bool
    status: Literal['ok', 'mismatch', 'no_data']
    reason: str
    basis: str
    period_start: str
    period_end: str
    taxpayer_type: str = Field(description='本行所属身份段的纳税人类型；切换月按段各返回一组')


class TaxCheckInvoiceLine(BaseModel):
    """核对属期内的发票明细：销项全部、进项仅已认证专票，与汇总口径一致。"""
    direction: str
    invoice_no: str | None
    issue_date: str
    invoice_type: str
    taxpayer_type: str = Field(description='本票所属身份段的纳税人类型')
    amount_without_tax_exact: str
    tax_amount_exact: str

    @field_validator("direction")
    @classmethod
    def _direction_from_enum(cls, value: str) -> str:
        if value not in INVOICE_DIRECTION_VALUES:
            raise ValueError(
                f"发票方向“{value}”不合法，合法值：{legal_values_text(INVOICE_DIRECTION_VALUES)}")
        return value


class TaxCheckSegment(BaseModel):
    """切换月里的一个身份段：段区间、身份、该段发票/账面窗口、该段核对与发票明细。

    与 #82 declaration-status 两段形态对齐：每段各自核对自己的销项/进项/账面余额，
    账面窗口（book_period_*）= 该段窗口与核对月日历的交集，与发票窗口同基准；
    未交增值税等累计余额取该段期末，口径差异由每行 basis 显式写明。
    """
    period: str = Field(description='该段的申报属期（YYYY-MM 或 YYYY-Qn）')
    taxpayer_type: str
    is_quarter: bool
    invoice_period_start: str
    invoice_period_end: str
    book_period_start: str
    book_period_end: str
    checks: list[TaxCheckItem]
    invoice_lines: list[TaxCheckInvoiceLine] = []


class IncomeTaxSummary(BaseModel):
    """所得税三额分离：系统测算 / 实际申报 / 实际缴款。"""
    system_estimated_tax_payable: Decimal | None = None
    declared_tax_payable: Decimal | None = None
    declared_prepaid_cumulative: Decimal | None = None
    declared_tax_supplement: Decimal | None = None
    paid_amount: Decimal = Decimal("0.00")
    diff_system_vs_declared: Decimal | None = None
    diff_declared_vs_paid: Decimal | None = None


class TaxDeclarationStatus(BaseModel):
    tax_type: str
    period: str
    status: str
    declared_amount: Decimal | None = None
    paid_amount: Decimal = Decimal("0.00")
    remaining_amount: Decimal | None = None
    snapshot_id: int | None = None
    unattributed_payment_count: int = 0
    unattributed_payment_amount: Decimal = Decimal("0.00")


class TaxCheckResponse(BaseModel):
    period: str
    period_start: str
    period_end: str
    declared_source: Literal['manual', 'snapshot'] = 'snapshot'
    segments: list[TaxCheckSegment] = []
    checks: list[TaxCheckItem]
    invoice_lines: list[TaxCheckInvoiceLine] = []
    income_tax_summary: IncomeTaxSummary = IncomeTaxSummary()
    declaration_status: list[TaxDeclarationStatus] = []
    all_passed: bool
    warnings: list[str]
