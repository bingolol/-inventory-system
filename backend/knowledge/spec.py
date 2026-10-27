"""规则规格与目录校验；seed 前先在这里挡住重复、缺来源和非法键。"""
import re
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from knowledge.registry import unknown_fact_keys

CATEGORY_REPORT = 'report_line'
CATEGORY_ACCOUNT = 'account'
CATEGORY_TAX = 'tax'
CATEGORIES = (CATEGORY_REPORT, CATEGORY_ACCOUNT, CATEGORY_TAX)

STATUS_ACTIVE = 'active'
STATUS_GAP = 'gap'
STATUS_DEPRECATED = 'deprecated'
STATUS_MISSING = 'missing'
STATUS_CONFLICT = 'conflict'
STATUSES = (STATUS_ACTIVE, STATUS_GAP, STATUS_DEPRECATED)

REPORT_TYPES = ('balance_sheet', 'income_statement', 'cash_flow_statement')
REPORT_PREFIX = {
    'balance_sheet': 'BS',
    'income_statement': 'IS',
    'cash_flow_statement': 'CF',
}
TAX_TYPES = ('vat', 'surcharge', 'cit', 'iit')
TAX_PREFIX = {'vat': 'VAT', 'surcharge': 'SUR', 'cit': 'CIT', 'iit': 'IIT'}

RULE_ID_PATTERN = re.compile(r'^KR-(BS|IS|CF|ACC|TAX)-[A-Z0-9]+(?:-[A-Z0-9]+)*$')
ISO_DATE_PATTERN = re.compile(r'^\d{4}-\d{2}-\d{2}$')


class CatalogError(ValueError):
    """目录自身不合法；属于开发期错误，不面向最终用户。"""


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    category: str
    title: str
    body: str
    applies_to: Mapping[str, object]
    effective_from: str
    source_doc: str
    source_clause: str
    effective_to: str | None = None
    conditions: Mapping[str, object] = field(default_factory=dict)
    official_url: str = ''
    examples: Sequence[str] = ()
    common_errors: Sequence[str] = ()
    status: str = STATUS_ACTIVE
    gap_reason: str = ''
    policy_fact_keys: Sequence[str] = ()
    version: int = 1

    def to_columns(self) -> dict:
        """转换成 ORM 内容列字典；version 由 seed 单独维护。"""
        return {
            'category': self.category,
            'title': self.title,
            'body': self.body,
            'applies_to': dict(self.applies_to),
            'conditions': dict(self.conditions),
            'effective_from': self.effective_from,
            'effective_to': self.effective_to,
            'source_doc': self.source_doc,
            'source_clause': self.source_clause,
            'official_url': self.official_url,
            'examples': list(self.examples),
            'common_errors': list(self.common_errors),
            'policy_fact_keys': list(self.policy_fact_keys),
            'status': self.status,
            'gap_reason': self.gap_reason,
        }


def scope_key(applies_to: Mapping[str, object]) -> tuple:
    """把适用范围压成可比较的键；空值不参与，税种可有多个业务场景。"""
    return tuple(sorted(
        (str(key), str(value))
        for key, value in (applies_to or {}).items()
        if value is not None and value != ''
    ))


def _require(condition, message) -> None:
    """断言目录校验条件。"""
    if not condition:
        raise CatalogError(message)


def validate_spec(spec: RuleSpec) -> None:
    """校验单条规则规格。"""
    _require(spec.rule_id and RULE_ID_PATTERN.match(spec.rule_id),
             f'规则编号不合法: {spec.rule_id!r}')
    _require(spec.category in CATEGORIES, f'{spec.rule_id}: 未知分类 {spec.category!r}')
    _require(spec.status in STATUSES, f'{spec.rule_id}: 未知状态 {spec.status!r}')
    _require(bool(spec.title.strip()), f'{spec.rule_id}: 标题不能为空')
    _require(bool(spec.body.strip()), f'{spec.rule_id}: 正文不能为空')
    _require(bool(spec.effective_from and ISO_DATE_PATTERN.match(spec.effective_from)),
             f'{spec.rule_id}: effective_from 必须是 YYYY-MM-DD')
    if spec.effective_to:
        _require(ISO_DATE_PATTERN.match(spec.effective_to),
                 f'{spec.rule_id}: effective_to 必须是 YYYY-MM-DD')
        _require(spec.effective_to >= spec.effective_from,
                 f'{spec.rule_id}: effective_to 早于 effective_from')
    _require(bool(spec.source_doc.strip()), f'{spec.rule_id}: source_doc 不能为空')
    _require(bool(spec.source_clause.strip()), f'{spec.rule_id}: source_clause 不能为空')
    _require(spec.version >= 1, f'{spec.rule_id}: version 必须 >= 1')

    unknown = unknown_fact_keys(spec.policy_fact_keys)
    _require(not unknown, f'{spec.rule_id}: 未知政策事实键 {unknown}')

    if spec.status == STATUS_GAP:
        _require(bool(spec.gap_reason.strip()), f'{spec.rule_id}: gap 必须写 gap_reason')

    if spec.category == CATEGORY_REPORT:
        _require(spec.rule_id.startswith('KR-'), f'{spec.rule_id}: 报表规则编号前缀不合法')
        report_type = spec.applies_to.get('report_type')
        _require(report_type in REPORT_TYPES,
                 f'{spec.rule_id}: report_type 必须是 {REPORT_TYPES}')
        expected = f'KR-{REPORT_PREFIX[report_type]}-'
        _require(spec.rule_id.startswith(expected),
                 f'{spec.rule_id}: 编号前缀应为 {expected}')
        line_no = spec.applies_to.get('line_no')
        _require(isinstance(line_no, int) and line_no > 0,
                 f'{spec.rule_id}: line_no 必须是正整数')
        allowed = {'report_type', 'line_no', 'business_scene'}
        _require(set(spec.applies_to) <= allowed,
                 f'{spec.rule_id}: 报表规则不支持的 applies_to 键 '
                 f'{set(spec.applies_to) - allowed}')
    elif spec.category == CATEGORY_ACCOUNT:
        code = str(spec.applies_to.get('account_code') or '')
        _require(code.isdigit(), f'{spec.rule_id}: account_code 必须是数字')
        _require(spec.rule_id == f'KR-ACC-{code}',
                 f'{spec.rule_id}: 科目规则编号应为 KR-ACC-{code}')
        allowed = {'account_code', 'business_scene'}
        _require(set(spec.applies_to) <= allowed,
                 f'{spec.rule_id}: 科目规则不支持的 applies_to 键 '
                 f'{set(spec.applies_to) - allowed}')
    else:
        tax_type = spec.applies_to.get('tax_type')
        _require(tax_type in TAX_TYPES, f'{spec.rule_id}: tax_type 必须是 {TAX_TYPES}')
        expected = f'KR-TAX-{TAX_PREFIX[tax_type]}-'
        _require(spec.rule_id.startswith(expected),
                 f'{spec.rule_id}: 编号前缀应为 {expected}')
        allowed = {'tax_type', 'business_scene'}
        _require(set(spec.applies_to) <= allowed,
                 f'{spec.rule_id}: 税种规则不支持的 applies_to 键 '
                 f'{set(spec.applies_to) - allowed}')
        if spec.status == STATUS_ACTIVE:
            _require(bool(spec.policy_fact_keys),
                     f'{spec.rule_id}: active 税种规则必须引用政策事实键')


def validate_catalog(specs: Sequence[RuleSpec]) -> list[RuleSpec]:
    """校验整份目录并返回列表；任何冲突都报错，不静默选一条。"""
    specs = list(specs)
    seen_ids = {}
    scopes = {}
    titles = {}
    for spec in specs:
        validate_spec(spec)
        if spec.rule_id in seen_ids:
            raise CatalogError(f'规则编号重复: {spec.rule_id}')
        seen_ids[spec.rule_id] = spec

        key = (spec.category, scope_key(spec.applies_to))
        # 报表行/科目是一行一规则；税种是同一 tax_type 下的一组规则，
        # 由标题唯一和 rule_id 唯一约束，不能按 tax_type 只留一条。
        if spec.category in (CATEGORY_REPORT, CATEGORY_ACCOUNT):
            if key in scopes:
                raise CatalogError(
                    f'同一适用范围出现多条规则: {scopes[key].rule_id} / {spec.rule_id} '
                    f'({dict(spec.applies_to)})')
            scopes[key] = spec

        title_key = (spec.category, spec.title.strip())
        if title_key in titles:
            raise CatalogError(
                f'同一分类标题重复: {titles[title_key].rule_id} / {spec.rule_id} '
                f'({spec.title})')
        titles[title_key] = spec
    return specs
