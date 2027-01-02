"""#30 报表预检的公开输入/输出模型；网页与测试共用。

GET 与刷新共用同一份 checks 结构，刷新额外返回 warning_ids 与新建/更新计数。
T2 追加跨表来源 ``sources``、0.01 策略字段和所得税四列桥。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from enums import ReportDifferenceScope

PrecheckLevel = Literal['passed', 'pending', 'must_fix', 'explainable']
PriorSource = Literal['saved_version', 'ledger', 'year_start']


class ReportPrecheckQuery(BaseModel):
    """预检定位：保存版本或当前账面锚点二选一。"""
    model_config = ConfigDict(extra='forbid')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)

    @model_validator(mode='after')
    def one_source(self):
        if (self.version_id is None) == (self.anchor_key is None):
            raise ValueError('version_id 与 anchor_key 必须二选一')
        return self


class MissingPeriod(BaseModel):
    period_start: str
    period_end: str
    label: str


class PrecheckSource(BaseModel):
    """检查用到的报表行/列与金额，保证差额可追到两表行次。"""
    statement: str
    statement_label: str
    line_code: str
    column: str
    column_label: str
    amount: str | None
    role: str


class PrecheckCheck(BaseModel):
    check_code: str
    statement: str
    statement_label: str
    line_no: int
    line_code: str
    name: str
    column: str
    column_label: str
    period_amount: str | None
    cumulative_amount: str | None
    prior_amount: str | None
    current_value: str | None
    expected_value: str | None
    difference: str | None
    level: PrecheckLevel
    level_label: str
    message: str
    prior_source: PriorSource | None
    prior_source_label: str | None
    missing_periods: list[MissingPeriod] = Field(default_factory=list)
    warning_id: int | None
    category: str | None
    scope: Literal[ReportDifferenceScope.LEDGER, ReportDifferenceScope.EXTERNAL] = ReportDifferenceScope.LEDGER
    difference_policy: str | None = None
    sources: list[PrecheckSource] = Field(default_factory=list)


class IncomeTaxBridgeColumn(BaseModel):
    key: str
    label: str
    amount: str | None
    source: str
    note: str


class IncomeTaxBridgeDifference(BaseModel):
    key: str
    label: str
    amount: str | None
    explanation: str
    equals_check: bool = False


class IncomeTaxBridge(BaseModel):
    columns: list[IncomeTaxBridgeColumn] = Field(default_factory=list)
    differences: list[IncomeTaxBridgeDifference] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    declaration_id: int | None = None
    declaration_period: str | None = None
    payment_ids: list[int] = Field(default_factory=list)


class TaxPaymentMismatchColumn(BaseModel):
    key: str
    label: str
    amount: str | None
    source: str
    note: str


class TaxPaymentMismatchDifference(BaseModel):
    key: str
    label: str
    amount: str | None
    explanation: str


class TaxPaymentMismatchBlock(BaseModel):
    """申报与缴款未匹配提示（桥差形状）：只展示差额来源，不推定、不调平。"""
    has_mismatch: bool = False
    rows_count: int = 0
    columns: list[TaxPaymentMismatchColumn] = Field(default_factory=list)
    differences: list[TaxPaymentMismatchDifference] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PrecheckCounts(BaseModel):
    passed: int
    pending: int
    must_fix: int
    explainable: int
    total: int


class RefreshSummary(BaseModel):
    created: int
    updated: int
    closed: int = 0


class ReportPrecheckResponse(BaseModel):
    report_type: str
    period_start: str
    period_end: str
    anchor_key: str
    version_id: int | None
    unit: str
    prior_source: PriorSource | None
    prior_source_label: str | None
    prior_period_start: str | None
    prior_period_end: str | None
    prior_version_id: int | None
    missing_periods: list[MissingPeriod] = Field(default_factory=list)
    checks: list[PrecheckCheck] = Field(default_factory=list)
    counts: PrecheckCounts
    income_tax_bridge: IncomeTaxBridge | None = None
    tax_payment_mismatch: TaxPaymentMismatchBlock | None = None
    skip_reason: str | None = None
    refreshed: bool
    refresh: RefreshSummary
    warning_ids: list[int] = Field(default_factory=list)
    generated_at: str
