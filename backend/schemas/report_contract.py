"""报表解释与警告共享契约的公开输入模型；网页与 MCP 共用。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enums import SOURCE_REF_TYPE_PATTERN

ReportType = Literal['monthly', 'quarterly', 'annual']
WarningSource = Literal['external_tax_page', 'internal_check', 'user_note']
WarningCategory = Literal['pending_confirm', 'must_fix', 'verify', 'explainable']
WarningDecision = Literal['must_fix', 'verify', 'explainable', 'resolve', 'waive']
SourceRole = Literal['amount', 'evidence', 'baseline', 'decision', 'rule']
Verification = Literal['confirmed', 'user_stated', 'system_query', 'unverified']


class SourceLinkInput(BaseModel):
    """来源链接的公开输入形状；标识不可为空，空标识在写入时落为缺口而不是假链接。

    来源类型取值由 enums 派生（单据族取 EntityType 成员、报表族取 ReportSourceKind 成员），
    接口经 `SOURCE_REF_TYPE_PATTERN` 校验；不在这里抄成员清单（护栏 G-32，#210）。
    打包目标 Python 3.10+，因此用 pattern 而不是 `Literal[*派生元组]`（3.11 语法）。
    """
    model_config = ConfigDict(extra='forbid')
    source_type: str = Field(..., pattern=SOURCE_REF_TYPE_PATTERN)
    source_id: str | int | None = None
    role: SourceRole = 'evidence'
    amount: Any = None
    period: str | None = None
    as_of: str | None = Field(None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    verification: Verification = 'unverified'
    note: str = Field(default='', max_length=2000)


class ReportWarningItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    row_code: str = Field(..., min_length=1, max_length=32, pattern=r'^[A-Za-z0-9_-]+$')
    column_code: str = Field(default='end_amount', min_length=1, max_length=32,
                             pattern=r'^[A-Za-z0-9_-]+$')
    field_label: str = Field(default='', max_length=200)
    current_value: Any = None
    expected_value: Any = None
    unit: Literal['元', '万元'] = '元'
    source_text: str = Field(default='', max_length=4000)
    category: WarningCategory = 'pending_confirm'
    source_links: list[SourceLinkInput] = Field(default_factory=list)


class ReportWarningImport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: WarningSource
    report_type: ReportType
    period_start: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    period_end: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    source_url: str = Field(default='', max_length=1000)
    source_date: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2})?$')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)
    items: list[ReportWarningItem] = Field(..., min_length=1, max_length=500)

    @model_validator(mode='after')
    def valid_period(self):
        if self.period_start > self.period_end:
            raise ValueError('报表属期顺序不正确')
        return self


class ReportWarningQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)


class ReportWarningSingleCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: WarningSource
    report_type: ReportType
    period_start: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    period_end: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    source_url: str = Field(default='', max_length=1000)
    source_date: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2})?$')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)
    item: ReportWarningItem


class ReportWarningDecisionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    warning_id: int = Field(..., gt=0)
    expected_revision: int = Field(..., ge=0)
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$')
    decision: WarningDecision
    reason: str = Field(..., min_length=1, max_length=2000, pattern=r'\S')
    evidence_refs: list[SourceLinkInput] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)
    explanation_draft_id: int | None = Field(None, gt=0)
    decided_at: datetime | None = None


class ReportBaselineCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    baseline_version_id: int = Field(..., gt=0)
    baseline_source: Literal['tax_bureau_filed_report', 'internal_report', 'other']
    decision_type: Literal['use_as_baseline', 'no_retroactive_correction', 'no_refund',
                           'no_adjustment', 'other']
    scope: Literal['balance_sheet', 'income_statement', 'tax', 'all']
    difference_items: list[dict] = Field(default_factory=list)
    evidence_refs: list[SourceLinkInput] = Field(default_factory=list)
    supersedes_id: int | None = Field(None, gt=0)
    note: str = Field(default='', max_length=4000)


class ReportExplanationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_key: str = Field(..., min_length=1, max_length=160)
    title: str = Field(..., min_length=1, max_length=200, pattern=r'\S')
    body_markdown: str = Field(default='', max_length=20000)
    body_plain: str = Field(default='', max_length=20000)
    warning_id: int | None = Field(None, gt=0)
    baseline_decision_id: int | None = Field(None, gt=0)
    rule_ids: list[str] = Field(default_factory=list)
    source_refs: list[SourceLinkInput] = Field(default_factory=list)
    supersedes_id: int | None = Field(None, gt=0)
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)

    @model_validator(mode='after')
    def requires_anchor_for_target_only(self):
        """#34：说明草稿可只解释一个报表数字，但必须能定位到报表锚点或版本。"""
        if self.warning_id is None and self.baseline_decision_id is None:
            if self.anchor_key is None and self.version_id is None:
                raise ValueError('仅解释报表行时至少提供 anchor_key 或 version_id')
        return self


class ReportExplanationUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str | None = Field(None, min_length=1, max_length=200, pattern=r'\S')
    body_markdown: str | None = Field(None, max_length=20000)
    body_plain: str | None = Field(None, max_length=20000)
    expected_revision: int = Field(..., ge=1)


class ReportExplanationUpdateRequest(ReportExplanationUpdate):
    explanation_id: int = Field(..., gt=0)


class ReportExplanationArchive(BaseModel):
    model_config = ConfigDict(extra='forbid')
    explanation_id: int = Field(..., gt=0)


class ReportExplanationConfirm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    explanation_id: int = Field(..., gt=0)
    expected_revision: int = Field(..., ge=1)


class NumberTraceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    statement: Literal['balance_sheet', 'income_statement', 'cash_flow_statement']
    line: str = Field(..., min_length=1, max_length=32)
    column: str | None = Field(None, max_length=32)
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)

    @model_validator(mode='after')
    def one_source(self):
        if (self.version_id is None) == (self.anchor_key is None):
            raise ValueError('version_id 与 anchor_key 必须二选一')
        return self


class ReportAnchorBind(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: int = Field(..., gt=0)


class ReportWarningTranslate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    report_type: ReportType
    period_start: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    period_end: str = Field(..., pattern=r'^\d{4}-\d{2}-\d{2}$')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)
    source: WarningSource = 'external_tax_page'
    source_url: str = Field(default='', max_length=1000)
    source_date: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2})?$')
    unit: Literal['元', '万元'] = '元'
    raw_text: str = Field(..., min_length=1, max_length=20000)

    @model_validator(mode='after')
    def valid_period(self):
        if self.period_start > self.period_end:
            raise ValueError('报表属期顺序不正确')
        return self


class ReportExplanationDraftRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    warning_id: int = Field(..., gt=0)
    version_id: int | None = Field(None, gt=0)
    extra_note: str = Field(default='', max_length=4000)


class ReportFillQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: int | None = Field(None, gt=0)
    anchor_key: str | None = Field(None, max_length=64)
    compare_version_id: int | None = Field(None, ge=0)

    @model_validator(mode='after')
    def one_source(self):
        if (self.version_id is None) == (self.anchor_key is None):
            raise ValueError('version_id 与 anchor_key 必须二选一')
        return self
