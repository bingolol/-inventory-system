"""报表解释与警告共享契约的公开输入模型；网页与 MCP 共用。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enums import SOURCE_REF_TYPE_PATTERN, ReportVerification
from .common import BusinessDate

ReportType = Literal['monthly', 'quarterly', 'annual']
WarningSource = Literal['external_tax_page', 'internal_check', 'user_note']
WarningCategory = Literal['pending_confirm', 'must_fix', 'verify', 'explainable']
WarningDecision = Literal['must_fix', 'verify', 'explainable', 'resolve', 'waive']
SourceRole = Literal['amount', 'evidence', 'baseline', 'decision', 'rule']
Verification = Literal[ReportVerification.CONFIRMED, ReportVerification.USER_STATED,
                       ReportVerification.SYSTEM_QUERY, ReportVerification.UNVERIFIED]


class SourceLinkInput(BaseModel):
    """来源链接的公开输入形状；标识不可为空，空标识在写入时落为缺口而不是假链接。

    来源类型取值由 enums 派生（单据族取 EntityType 成员、报表族取 ReportSourceKind 成员），
    接口经 `SOURCE_REF_TYPE_PATTERN` 校验；不在这里抄成员清单（护栏 G-32，#210）。
    打包目标 Python 3.10+，因此用 pattern 而不是 `Literal[*派生元组]`（3.11 语法）。
    """
    model_config = ConfigDict(extra='forbid')
    source_type: str = Field(..., pattern=SOURCE_REF_TYPE_PATTERN,
        description='来源类型：单据族取业务单据类型，报表族取报表来源类型；合法值以系统枚举为准。')
    source_id: str | int | None = Field(None,
        description='来源记录的编号或标识，必须能查回原表；未知留空会落为缺口，不发假链接。')
    role: SourceRole = Field('evidence',
        description='来源角色：amount=金额依据 / evidence=证据 / baseline=基准 / decision=决定 / rule=规则。')
    amount: Any = Field(None, description='来源金额（与报表行同口径）；未知留空，不填 0。')
    period: str | None = Field(None, description='来源所属期间，如 2026-09 或起止日期。')
    as_of: str | None = Field(None, pattern=r'^\d{4}-\d{2}-\d{2}$',
        description='来源口径截止日 YYYY-MM-DD。')
    verification: Verification = Field(ReportVerification.UNVERIFIED,
        description='核验状态：confirmed=已核对 / user_stated=用户口述 / system_query=系统查询 / unverified=未核实。')
    note: str = Field(default='', max_length=2000, description='来源说明，只写可核对的事实。')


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
    version_id: int | None = Field(None, gt=0,
        description='固定报表版本编号；用于查询已保存版本的警告。')
    anchor_key: str | None = Field(None, max_length=64,
        description='未保存报表锚点键；用于查询尚未保存为版本的报表警告。')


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
    warning_id: int = Field(..., gt=0,
        description='报表警告编号，取自 list_report_warnings 返回的 id。')
    expected_revision: int = Field(..., ge=0,
        description='警告当前决定版本，取自 list_report_warnings 返回的 revision；首次决定传 0。')
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$',
        description='警告事实指纹，取自 list_report_warnings 返回的 fingerprint；不一致表示警告已变化。')
    decision: WarningDecision = Field(
        description='处理决定：must_fix=必须修复 / verify=待核实 / explainable=可解释 / resolve=已解决 / waive=豁免。')
    reason: str = Field(..., min_length=1, max_length=2000, pattern=r'\S',
        description='用户明确说明的理由，不能代填。')
    evidence_refs: list[SourceLinkInput] = Field(default_factory=list,
        description='证据来源列表；每条来源必须能回查，未知不编。')
    rule_ids: list[str] = Field(default_factory=list,
        description='引用的知识规则编号；没有就留空。')
    explanation_draft_id: int | None = Field(None, gt=0,
        description='关联的说明草稿编号（可选），取自 save_explanation_draft 返回的 id。')
    decided_at: BusinessDate | None = Field(None,
        description='决定日期（可选）YYYY-MM-DD；给了带时区的时刻按北京时间换算，不传由系统记录当前时间。')


class ReportBaselineCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    baseline_version_id: int = Field(..., gt=0,
        description='作为历史基准的已保存报表版本编号。')
    baseline_source: Literal['tax_bureau_filed_report', 'internal_report', 'other'] = Field(
        description='基准来源：tax_bureau_filed_report=税局报送版 / internal_report=内部报表 / other=其他。')
    decision_type: Literal['use_as_baseline', 'no_retroactive_correction', 'no_refund',
                           'no_adjustment', 'other'] = Field(
        description='决定类型：use_as_baseline=作为基准 / no_retroactive_correction=不追溯更正 / '
                    'no_refund=不申请退税 / no_adjustment=不作调整 / other=其他。')
    scope: Literal['balance_sheet', 'income_statement', 'tax', 'all'] = Field(
        description='适用范围：balance_sheet=资产负债表 / income_statement=利润表 / tax=税务 / all=全部。')
    difference_items: list[dict] = Field(default_factory=list,
        description='差异明细列表；每项写明报表行次与差额，没有差异留空。')
    evidence_refs: list[SourceLinkInput] = Field(default_factory=list,
        description='证据来源列表；每条来源必须能回查。')
    supersedes_id: int | None = Field(None, gt=0,
        description='被本决定替代的旧基准决定编号；新增时留空。')
    note: str = Field(default='', max_length=4000,
        description='基准决定说明，只写用户确认的口径。')


class ReportExplanationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_key: str = Field(..., min_length=1, max_length=160,
        description='说明针对的报表行键；与 version_id 或 anchor_key 一起定位。')
    title: str = Field(..., min_length=1, max_length=200, pattern=r'\S',
        description='说明标题。')
    body_markdown: str = Field(default='', max_length=20000,
        description='说明正文 Markdown 版本。')
    body_plain: str = Field(default='', max_length=20000,
        description='说明正文纯文本版本；内容应与 Markdown 版一致。')
    warning_id: int | None = Field(None, gt=0,
        description='关联的报表警告编号（可选）。')
    baseline_decision_id: int | None = Field(None, gt=0,
        description='关联的历史基准决定编号（可选）。')
    rule_ids: list[str] = Field(default_factory=list,
        description='引用的知识规则编号；没有就留空。')
    source_refs: list[SourceLinkInput] = Field(default_factory=list,
        description='来源链接列表；每条来源必须能回查。')
    supersedes_id: int | None = Field(None, gt=0,
        description='被本说明替代的旧说明编号；新草稿留空。')
    version_id: int | None = Field(None, gt=0,
        description='绑定的固定报表版本编号；与 anchor_key 二选一。')
    anchor_key: str | None = Field(None, max_length=64,
        description='未保存报表锚点键；与 version_id 二选一。')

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
    explanation_id: int = Field(..., gt=0,
        description='说明草稿编号，取自 save_explanation_draft 返回的 id。')
    expected_revision: int = Field(..., ge=1,
        description='说明草稿当前版本，取自草稿查询返回的 revision；确认后不可修改，只能新增修订。')


class NumberTraceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    statement: Literal['balance_sheet', 'income_statement', 'cash_flow_statement'] = Field(
        description='报表：balance_sheet=资产负债表 / income_statement=利润表 / cash_flow_statement=现金流量表。')
    line: str = Field(..., min_length=1, max_length=32,
        description='报表行次或行键，按 get_financial_report 返回的行次填写。')
    column: str | None = Field(None, max_length=32,
        description='金额列口径：end_amount / start_amount / period_amount / cumulative_amount / prior_amount；不传按默认列。')
    version_id: int | None = Field(None, gt=0,
        description='固定报表版本编号；与 anchor_key 二选一。')
    anchor_key: str | None = Field(None, max_length=64,
        description='未保存报表锚点键；与 version_id 二选一。')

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
    version_id: int | None = Field(None, gt=0,
        description='固定报表版本编号；与 anchor_key 二选一。')
    anchor_key: str | None = Field(None, max_length=64,
        description='未保存报表锚点键；与 version_id 二选一。')
    compare_version_id: int | None = Field(None, ge=0,
        description='对照版本编号：不传自动取同类型同属期的上一版；传 0 不设对照；'
                    '传具体编号须与当前报表同类型同属期且不能是当前版本。')

    @model_validator(mode='after')
    def one_source(self):
        if (self.version_id is None) == (self.anchor_key is None):
            raise ValueError('version_id 与 anchor_key 必须二选一')
        return self
