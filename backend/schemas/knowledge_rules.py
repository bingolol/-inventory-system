"""知识规则只读响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, computed_field


class SourceOut(BaseModel):
    """规则来源。"""

    model_config = ConfigDict(from_attributes=True)

    source_type: str
    title: str
    document_no: str = ''
    url: str = ''
    publish_date: str = ''
    review_date: str = ''
    excerpt: str = ''
    is_primary: bool = False


class LinkOut(BaseModel):
    """规则关联目标。"""

    model_config = ConfigDict(from_attributes=True)

    target_type: str
    target_key: str


class RuleOut(BaseModel):
    """规则版本的只读输出，来源/关联由 ORM 关系映射。"""

    model_config = ConfigDict(from_attributes=True)

    rule_id: str
    version: int
    domain: str
    scope: str
    account_id: int | None = None
    title: str
    body: str
    conditions: dict
    effective_from: str
    effective_to: str | None = None
    status: str
    verification_status: str
    verification_note: str = ''
    examples: list
    common_errors: list
    learning_card: dict | None = None
    sources: list[SourceOut]
    links: list[LinkOut]

    @computed_field
    @property
    def effective_period(self) -> str:
        """生效期展示文本。"""
        return f'{self.effective_from} 至 {self.effective_to or "今"}'

    @computed_field
    @property
    def primary_source(self) -> SourceOut | None:
        """主来源；服务层会先检查主来源唯一性。"""
        return next((source for source in self.sources if source.is_primary), None)

    @computed_field
    @property
    def gap_reason(self) -> str:
        """待核实原因；已核实为空。"""
        if self.verification_status != 'verified':
            return self.verification_note or '规则待核实'
        primaries = [source for source in self.sources if source.is_primary]
        if len(primaries) > 1:
            return '规则来源主记录冲突'
        if not primaries:
            return '规则缺少主来源'
        return ''


class RuleGapOut(BaseModel):
    """目标期末没有生效规则时的显式 gap。"""

    rule_id: str
    status: str = 'gap'
    title: str = '规则待补充'
    gap_reason: str
    effective_period: str = ''
    version: int | None = None


class RuleListOut(BaseModel):
    """规则列表响应。"""

    items: list[RuleOut]
    total: int
    gaps: list[dict]
