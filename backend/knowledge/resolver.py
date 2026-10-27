"""规则版本解析：scope 优先级、生效期与历史版本选择。"""
from dataclasses import dataclass
from datetime import date
from typing import Iterable

from models_knowledge import KnowledgeRule, KnowledgeRuleLink, KnowledgeRuleSource

ELIGIBLE_STATUSES = ('active', 'superseded')


class RuleVersionConflict(ValueError):
    """同一规则在目标期末无法唯一解析。"""


@dataclass
class RuleRecord:
    rule: KnowledgeRule
    sources: list[KnowledgeRuleSource]
    links: list[KnowledgeRuleLink]

    @property
    def primary_source(self):
        """返回唯一主来源；没有时返回 None。"""
        return next((source for source in self.sources if source.is_primary), None)


def _as_of_date(as_of: str | date | None) -> str:
    """把目标期末规范成 ISO 日期字符串。"""
    if as_of is None:
        return date.today().isoformat()
    if isinstance(as_of, date):
        return as_of.isoformat()
    return str(as_of)


def _covers(rule: KnowledgeRule, as_of: str) -> bool:
    """规则生效期是否覆盖目标期末。"""
    if rule.effective_from > as_of:
        return False
    return not rule.effective_to or rule.effective_to >= as_of


def _scope_priority(rule: KnowledgeRule, account_id: int | None) -> int:
    """ledger 规则优先于 global；不匹配账本的 ledger 规则不参与。"""
    if rule.scope == 'ledger':
        return 2 if account_id is not None and rule.account_id == account_id else 0
    return 1


def in_scope(rule: KnowledgeRule, account_id: int | None) -> bool:
    """规则是否对指定账本可见：global 始终可见，ledger 必须匹配 account_id。"""
    return _scope_priority(rule, account_id) > 0


def matches_version_query(rule: KnowledgeRule, version: int,
                          as_of: str | None = None,
                          account_id: int | None = None) -> bool:
    """精确版本查询的统一过滤：版本、账本归属与显式目标期末的生效期。"""
    if rule.version != version or not in_scope(rule, account_id):
        return False
    return as_of is None or _covers(rule, as_of)


def _resolve_group(records: Iterable[RuleRecord], as_of: str,
                   account_id: int | None) -> RuleRecord | None:
    """在同一 rule_id 内选 scope 优先、effective_from 最新的版本。"""
    eligible = [
        record for record in records
        if record.rule.status in ELIGIBLE_STATUSES
        and _covers(record.rule, as_of)
        and _scope_priority(record.rule, account_id) > 0
    ]
    if not eligible:
        return None
    priority = max(_scope_priority(record.rule, account_id) for record in eligible)
    eligible = [record for record in eligible
                if _scope_priority(record.rule, account_id) == priority]
    latest_from = max(record.rule.effective_from for record in eligible)
    latest = [record for record in eligible if record.rule.effective_from == latest_from]
    if len({(record.rule.rule_id, record.rule.version) for record in latest}) > 1:
        raise RuleVersionConflict(
            f'{latest[0].rule.rule_id} 在 {as_of} 有多个同起始日版本: '
            + ', '.join(f'v{record.rule.version}' for record in latest)
        )
    return latest[0]


def load_records(db) -> list[RuleRecord]:
    """一次加载规则、来源和关联，供 API/覆盖矩阵批量解析。"""
    rules = db.query(KnowledgeRule).all()
    sources = db.query(KnowledgeRuleSource).all()
    links = db.query(KnowledgeRuleLink).all()
    source_map = {}
    for source in sources:
        source_map.setdefault(source.rule_version_id, []).append(source)
    link_map = {}
    for link in links:
        link_map.setdefault(link.rule_version_id, []).append(link)
    return [
        RuleRecord(rule=rule, sources=source_map.get(rule.id, []),
                   links=link_map.get(rule.id, []))
        for rule in rules
    ]


def resolve_rule(records: Iterable[RuleRecord], rule_id: str,
                 as_of: str | date | None = None,
                 account_id: int | None = None,
                 version: int | None = None) -> RuleRecord | None:
    """按 rule_id 解析版本；精确版本同样受账本范围与显式目标期末约束。"""
    target_as_of = _as_of_date(as_of)
    candidates = [record for record in records if record.rule.rule_id == rule_id]
    if version is not None:
        query_as_of = target_as_of if as_of is not None else None
        for record in candidates:
            if matches_version_query(record.rule, version, as_of=query_as_of,
                                     account_id=account_id):
                return record
        return None
    return _resolve_group(candidates, target_as_of, account_id)


def resolve_target(records: Iterable[RuleRecord], target_type: str, target_key: str,
                   as_of: str | date | None = None,
                   account_id: int | None = None) -> list[RuleRecord]:
    """解析一个目标上的全部规则；每个 rule_id 取目标期末有效的最新版本。"""
    as_of = _as_of_date(as_of)
    by_rule_id = {}
    for record in records:
        if not any(link.target_type == target_type and link.target_key == target_key
                   for link in record.links):
            continue
        by_rule_id.setdefault(record.rule.rule_id, []).append(record)
    resolved = []
    for rule_id in sorted(by_rule_id):
        chosen = _resolve_group(by_rule_id[rule_id], as_of, account_id)
        if chosen is not None:
            resolved.append(chosen)
    return resolved
