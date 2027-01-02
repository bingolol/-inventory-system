"""规则规格、来源/关联/缺口校验与 YAML 目录加载。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence

import yaml

from enums import KNOWLEDGE_RULE_STATUS_VALUES, KNOWLEDGE_TARGET_TYPE_VALUES, KnowledgeRuleStatus
from knowledge.registry import POLICY_FACT_KEYS
from knowledge.targets import expected_target_map, validate_target

DOMAINS = ('accounting', 'tax')
SCOPES = ('global', 'ledger')
STATUSES = KNOWLEDGE_RULE_STATUS_VALUES
SOURCE_TYPES = (
    'law', 'regulation', 'official_guidance', 'project_doc', 'internal_decision',
)
OFFICIAL_SOURCE_TYPES = ('law', 'regulation', 'official_guidance')
VERIFICATION_STATUSES = ('verified', 'pending')
GAP_STATUSES = ('pending', 'waived')
TARGET_TYPES = KNOWLEDGE_TARGET_TYPE_VALUES
LEARNING_CARD_FIELDS = ('definition', 'judge_points', 'common_errors', 'impact')
OFFICIAL_HOSTS = (
    'chinatax.gov.cn', 'mof.gov.cn', 'npc.gov.cn', 'gov.cn',
)
RULE_ID_PATTERN = re.compile(r'^(ACC|TAX)-[A-Z0-9]+-\d{3,}$')
ISO_DATE_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}$')


class CatalogError(ValueError):
    """目录自身不合法；属于开发期错误，不面向最终用户。"""


@dataclass(frozen=True)
class SourceSpec:
    source_type: str
    title: str
    document_no: str = ''
    url: str = ''
    publish_date: str = ''
    review_date: str = ''
    excerpt: str = ''
    is_primary: bool = False


@dataclass(frozen=True)
class LinkSpec:
    target_type: str
    target_key: str


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    version: int
    domain: str
    scope: str
    title: str
    body: str
    effective_from: str
    status: str
    sources: Sequence[SourceSpec]
    links: Sequence[LinkSpec]
    account_id: int | None = None
    effective_to: str | None = None
    supersedes_version: int | None = None
    conditions: Mapping[str, object] = field(default_factory=dict)
    verification_status: str = 'verified'
    verification_note: str = ''
    examples: Sequence[str] = ()
    common_errors: Sequence[str] = ()
    learning_card: Mapping[str, object] | None = None

    @property
    def key(self) -> tuple:
        """rule_id + version 唯一键。"""
        return (self.rule_id, self.version)

    @property
    def scope_key(self) -> str:
        """global 或 ledger:<account_id> 的 scope 键。"""
        return self.scope if self.scope == 'global' else f'ledger:{self.account_id}'


@dataclass(frozen=True)
class GapSpec:
    target_type: str
    target_key: str
    reason: str
    scope: str = 'global'
    account_id: int | None = None
    status: str = 'waived'
    source_note: str = ''

    @property
    def scope_key(self) -> str:
        """global 或 ledger:<account_id> 的 scope 键。"""
        return self.scope if self.scope == 'global' else f'ledger:{self.account_id}'


@dataclass(frozen=True)
class Catalog:
    rules: Sequence[RuleSpec]
    gaps: Sequence[GapSpec]


def _require(condition, message) -> None:
    """断言目录校验条件。"""
    if not condition:
        raise CatalogError(message)


def _validate_date(value: str, field_name: str, *, required: bool) -> None:
    """校验 ISO 日期，空值按 required 决定是否允许。"""
    if not value:
        _require(not required, f'{field_name} 不能为空')
        return
    _require(bool(ISO_DATE_PATTERN.match(value)), f'{field_name} 必须是 YYYY-MM-DD')


def _source_is_official(source: SourceSpec) -> bool:
    """来源是否为可核验的官方来源。"""
    if source.source_type not in OFFICIAL_SOURCE_TYPES:
        return False
    if source.url:
        host = source.url.split('/')[2] if '://' in source.url else ''
        return any(host == allowed or host.endswith('.' + allowed)
                   for allowed in OFFICIAL_HOSTS)
    return bool(source.document_no)


def _validate_source(source: SourceSpec, rule: RuleSpec) -> None:
    """校验来源类型、标题、日期和链接。"""
    _require(source.source_type in SOURCE_TYPES,
             f'{rule.rule_id}: 未知来源类型 {source.source_type!r}')
    _require(bool(source.title.strip()), f'{rule.rule_id}: 来源标题不能为空')
    _validate_date(source.publish_date, f'{rule.rule_id} source.publish_date', required=False)
    _validate_date(source.review_date, f'{rule.rule_id} source.review_date', required=False)
    if source.url:
        _require(source.url.startswith(('https://', 'http://')),
                 f'{rule.rule_id}: 来源链接必须是 http(s)')


def _validate_learning_card(card, rule: RuleSpec) -> None:
    """学习卡只放结构化摘要；字段可缺省，但不接受空文本或未知字段。"""
    if card is None:
        return
    _require(isinstance(card, Mapping),
             f'{rule.rule_id}: learning_card 必须是对象')
    _require(bool(card), f'{rule.rule_id}: learning_card 不能为空对象，没有内容时留空')
    unknown = set(card) - set(LEARNING_CARD_FIELDS)
    _require(not unknown, f'{rule.rule_id}: learning_card 包含未知字段 {unknown}')
    for key, value in card.items():
        if key == 'common_errors':
            if isinstance(value, str):
                _require(bool(value.strip()),
                         f'{rule.rule_id}: learning_card.common_errors 不能为空文本')
                continue
            _require(isinstance(value, (list, tuple)) and bool(value)
                     and all(isinstance(item, str) and item.strip() for item in value),
                     f'{rule.rule_id}: learning_card.common_errors 必须是文本或文本列表')
            continue
        _require(isinstance(value, str) and bool(value.strip()),
                 f'{rule.rule_id}: learning_card.{key} 必须是非空文本')


def validate_rule(rule: RuleSpec) -> None:
    """校验单条规则版本及其来源/关联。"""
    _require(bool(RULE_ID_PATTERN.match(rule.rule_id)),
             f'规则编号不合法: {rule.rule_id!r}')
    prefix_domain = 'accounting' if rule.rule_id.startswith('ACC-') else 'tax'
    _require(rule.domain == prefix_domain,
             f'{rule.rule_id}: domain 应为 {prefix_domain}')
    _require(rule.domain in DOMAINS, f'{rule.rule_id}: 未知 domain {rule.domain!r}')
    _require(rule.scope in SCOPES, f'{rule.rule_id}: 未知 scope {rule.scope!r}')
    _require(rule.status in STATUSES, f'{rule.rule_id}: 未知 status {rule.status!r}')
    _require(rule.version >= 1, f'{rule.rule_id}: version 必须 >= 1')
    _require(bool(rule.title.strip()), f'{rule.rule_id}: 标题不能为空')
    _require(bool(rule.body.strip()), f'{rule.rule_id}: 正文不能为空')
    _validate_date(rule.effective_from, f'{rule.rule_id}.effective_from', required=True)
    _validate_date(rule.effective_to or '', f'{rule.rule_id}.effective_to', required=False)
    if rule.effective_to:
        _require(rule.effective_to >= rule.effective_from,
                 f'{rule.rule_id}: effective_to 早于 effective_from')
    _require(rule.verification_status in VERIFICATION_STATUSES,
             f'{rule.rule_id}: 未知 verification_status')
    if rule.verification_status == 'pending':
        _require(bool(rule.verification_note.strip()),
                 f'{rule.rule_id}: pending 必须写 verification_note')
    if rule.scope == 'ledger':
        _require(isinstance(rule.account_id, int) and rule.account_id > 0,
                 f'{rule.rule_id}: ledger 规则必须带 account_id')
    else:
        _require(rule.account_id is None, f'{rule.rule_id}: global 规则不能带 account_id')
    if rule.supersedes_version is not None:
        _require(0 < rule.supersedes_version < rule.version,
                 f'{rule.rule_id}: supersedes_version 必须小于当前版本')
    _validate_learning_card(rule.learning_card, rule)

    fact_keys = rule.conditions.get('policy_fact_keys') or []
    if rule.domain == 'tax' and rule.status == KnowledgeRuleStatus.ACTIVE:
        _require(bool(fact_keys), f'{rule.rule_id}: active 税种规则必须引用 #40 政策事实键')
    unknown_facts = set(fact_keys) - POLICY_FACT_KEYS
    _require(not unknown_facts, f'{rule.rule_id}: 未知政策事实键 {unknown_facts}')

    _require(len(rule.sources) > 0, f'{rule.rule_id}: 至少需要一条来源')
    for source in rule.sources:
        _validate_source(source, rule)
    primary = [source for source in rule.sources if source.is_primary]
    _require(len(primary) == 1, f'{rule.rule_id}: 必须有且只有一条 primary 来源')

    if rule.status == KnowledgeRuleStatus.ACTIVE:
        _require(len(rule.links) > 0, f'{rule.rule_id}: active 规则至少一个关联目标')
        if rule.domain == 'tax' and rule.verification_status == 'verified':
            official = [source for source in rule.sources if _source_is_official(source)]
            _require(bool(official), f'{rule.rule_id}: active 税种规则需要官方来源')
            complete = [
                source for source in official
                if (source.document_no or source.url)
                and source.publish_date and source.review_date
            ]
            _require(bool(complete),
                     f'{rule.rule_id}: 官方来源需有文号/链接、发布日期和查阅日期；'
                     '否则 verification_status 必须为 pending')
    seen = set()
    for link in rule.links:
        _require(link.target_type in TARGET_TYPES,
                 f'{rule.rule_id}: 未知 target_type {link.target_type!r}')
        validate_target(link.target_type, link.target_key)
        key = (link.target_type, link.target_key)
        _require(key not in seen, f'{rule.rule_id}: 重复关联目标 {key}')
        seen.add(key)


def validate_gap(gap: GapSpec) -> None:
    """校验显式缺口。"""
    _require(gap.target_type in TARGET_TYPES, f'未知 target_type: {gap.target_type!r}')
    validate_target(gap.target_type, gap.target_key)
    _require(gap.scope in SCOPES, f'未知 gap scope: {gap.scope!r}')
    _require(gap.status in GAP_STATUSES, f'未知 gap status: {gap.status!r}')
    _require(bool(gap.reason.strip()), 'gap 必须写 reason')
    if gap.scope == 'ledger':
        _require(isinstance(gap.account_id, int) and gap.account_id > 0,
                 'ledger gap 必须带 account_id')
    else:
        _require(gap.account_id is None, 'global gap 不能带 account_id')


def validate_catalog(catalog: Catalog, require_coverage: bool = True) -> Catalog:
    """校验整份目录：唯一性、版本冲突与覆盖完整性。

    require_coverage=False 只用于历史快照（如 #36 的 baseline fixture）：这类目录
    记录的是当时的科目表现状，拿现役账套要求它补规则会把审计凭证当缺口报错。
    """
    rule_keys = set()
    targets = set()
    for rule in catalog.rules:
        validate_rule(rule)
        _require(rule.key not in rule_keys, f'规则版本重复: {rule.key}')
        rule_keys.add(rule.key)
        if rule.status in (KnowledgeRuleStatus.ACTIVE, KnowledgeRuleStatus.SUPERSEDED):
            for link in rule.links:
                targets.add((link.target_type, link.target_key))

    gap_keys = set()
    for gap in catalog.gaps:
        validate_gap(gap)
        key = (gap.target_type, gap.target_key, gap.scope_key)
        _require(key not in gap_keys, f'缺口目标重复: {key}')
        gap_keys.add(key)

    # 同一 rule_id/scope/account_id 下，两个 active 版本不能从同一天开始，
    # 否则目标期末无法唯一解析。
    active_starts = {}
    for rule in catalog.rules:
        if rule.status != KnowledgeRuleStatus.ACTIVE:
            continue
        key = (rule.rule_id, rule.scope_key, rule.effective_from)
        _require(key not in active_starts,
                 f'{rule.rule_id}: 同一天开始多个 active 版本，无法唯一解析')
        active_starts[key] = rule.version

    if require_coverage:
        for target_type, target_key in expected_target_map():
            if (target_type, target_key) not in targets:
                _require((target_type, target_key, 'global') in gap_keys,
                         f'目标缺少规则或显式缺口: {target_type}:{target_key}')
    return catalog


def _source_from_dict(data: Mapping) -> SourceSpec:
    """从 YAML 字典构造来源 spec。"""
    allowed = {
        'source_type', 'title', 'document_no', 'url', 'publish_date',
        'review_date', 'excerpt', 'is_primary',
    }
    unknown = set(data) - allowed
    _require(not unknown, f'来源包含未知字段: {unknown}')
    return SourceSpec(**data)


def _link_from_dict(data: Mapping) -> LinkSpec:
    """从 YAML 字典构造关联 spec。"""
    unknown = set(data) - {'target_type', 'target_key'}
    _require(not unknown, f'关联包含未知字段: {unknown}')
    return LinkSpec(**data)


def _rule_from_dict(data: Mapping) -> RuleSpec:
    """从 YAML 字典构造规则 spec。"""
    allowed = {
        'rule_id', 'version', 'domain', 'scope', 'account_id', 'title', 'body',
        'conditions', 'effective_from', 'effective_to', 'supersedes_version',
        'status', 'verification_status', 'verification_note', 'examples',
        'common_errors', 'learning_card', 'sources', 'links',
    }
    unknown = set(data) - allowed
    _require(not unknown, f'规则包含未知字段: {unknown}')
    payload = dict(data)
    if payload.get('learning_card') is not None:
        payload['learning_card'] = dict(payload['learning_card'])
    payload['sources'] = [_source_from_dict(item) for item in payload.get('sources', [])]
    payload['links'] = [_link_from_dict(item) for item in payload.get('links', [])]
    return RuleSpec(**payload)


def _gap_from_dict(data: Mapping) -> GapSpec:
    """从 YAML 字典构造缺口 spec。"""
    allowed = {
        'target_type', 'target_key', 'reason', 'scope', 'account_id', 'status',
        'source_note',
    }
    unknown = set(data) - allowed
    _require(not unknown, f'缺口包含未知字段: {unknown}')
    return GapSpec(**data)


def load_catalog(directory: Path, require_coverage: bool = True) -> Catalog:
    """加载目录下所有 YAML；每个文件可有 rules/gaps 两个列表。"""
    rules = []
    gaps = []
    for path in sorted(Path(directory).glob('*.yaml')):
        data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        _require(isinstance(data, dict), f'{path}: YAML 顶层必须是对象')
        unknown = set(data) - {'rules', 'gaps'}
        _require(not unknown, f'{path}: 未知顶层字段 {unknown}')
        rules.extend(_rule_from_dict(item) for item in data.get('rules', []))
        gaps.extend(_gap_from_dict(item) for item in data.get('gaps', []))
    return validate_catalog(Catalog(rules=rules, gaps=gaps), require_coverage=require_coverage)
