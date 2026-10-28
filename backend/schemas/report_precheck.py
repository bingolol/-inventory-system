"""#30 T1 报表预检的公开输入/输出模型；网页与测试共用。

GET 与刷新共用同一份 checks 结构，刷新额外返回 warning_ids 与新建/更新计数。
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class PrecheckCounts(BaseModel):
    passed: int
    pending: int
    must_fix: int
    explainable: int
    total: int


class RefreshSummary(BaseModel):
    created: int
    updated: int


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
    skip_reason: str | None = None
    refreshed: bool
    refresh: RefreshSummary
    warning_ids: list[int] = Field(default_factory=list)
    generated_at: str
