"""YAML 规则目录的校验、幂等 upsert 与数据库对比。"""
from __future__ import annotations

from datetime import datetime

from enums import KnowledgeRuleStatus
from knowledge.coverage import build_coverage, validate_coverage
from knowledge.resolver import load_records
from knowledge.spec import Catalog, CatalogError, GapSpec, RuleSpec
from models_knowledge import (
    KnowledgeRule, KnowledgeRuleGap, KnowledgeRuleLink, KnowledgeRuleSource,
)


def _rule_content(spec: RuleSpec) -> dict:
    """规则 spec 的可比较内容列。"""
    return {
        'domain': spec.domain,
        'scope': spec.scope,
        'account_id': spec.account_id,
        'title': spec.title,
        'body': spec.body,
        'conditions': dict(spec.conditions),
        'effective_from': spec.effective_from,
        'effective_to': spec.effective_to,
        'status': spec.status,
        'verification_status': spec.verification_status,
        'verification_note': spec.verification_note,
        'examples': list(spec.examples),
        'common_errors': list(spec.common_errors),
        'learning_card': dict(spec.learning_card) if spec.learning_card else None,
    }


def _source_tuple(source) -> tuple:
    """ORM 来源行的比较元组。"""
    return (
        source.source_type, source.title, source.document_no, source.url,
        source.publish_date, source.review_date, source.excerpt, bool(source.is_primary),
    )


def _link_tuple(link) -> tuple:
    """ORM 关联行的比较元组。"""
    return (link.target_type, link.target_key)


def _spec_source_tuple(source) -> tuple:
    """YAML 来源 spec 的比较元组。"""
    return (
        source.source_type, source.title, source.document_no, source.url,
        source.publish_date, source.review_date, source.excerpt, bool(source.is_primary),
    )


def _spec_link_tuple(link) -> tuple:
    """YAML 关联 spec 的比较元组。"""
    return (link.target_type, link.target_key)


def _source_identity(source) -> tuple:
    """来源除 URL 外的比较元组；用于识别仅补链接的元数据修正。"""
    return (
        source.source_type, source.title, source.document_no,
        source.publish_date, source.review_date, source.excerpt,
        bool(source.is_primary),
    )


def _only_url_source_change(existing_sources, spec_sources) -> bool:
    """判断来源差异是否只是 URL 变化。"""
    return sorted(_source_identity(source) for source in existing_sources) == sorted(
        _source_identity(source) for source in spec_sources)


def _diff(row: KnowledgeRule, spec: RuleSpec, sources, links,
          supersedes_id: int | None = None,
          check_supersedes: bool = True) -> list[str]:
    """比较数据库行与 YAML，返回差异项。"""
    content = _rule_content(spec)
    problems = [
        f'{key} 不一致' for key, value in content.items()
        if getattr(row, key) != value
    ]
    if check_supersedes and row.supersedes_id != supersedes_id:
        problems.append('supersedes_id 不一致')
    existing_sources = sorted(_source_tuple(source) for source in sources)
    expected_sources = sorted(_spec_source_tuple(source) for source in spec.sources)
    if existing_sources != expected_sources:
        problems.append('来源不一致')
    existing_links = sorted(_link_tuple(link) for link in links)
    expected_links = sorted(_spec_link_tuple(link) for link in spec.links)
    if existing_links != expected_links:
        problems.append('关联目标不一致')
    return problems


def _replace_sources_links(db, row: KnowledgeRule, spec: RuleSpec) -> None:
    """重建某规则版本的来源和关联目标。"""
    db.query(KnowledgeRuleSource).filter(
        KnowledgeRuleSource.rule_version_id == row.id).delete(synchronize_session=False)
    db.query(KnowledgeRuleLink).filter(
        KnowledgeRuleLink.rule_version_id == row.id).delete(synchronize_session=False)
    for source in spec.sources:
        db.add(KnowledgeRuleSource(
            rule_version_id=row.id,
            source_type=source.source_type,
            title=source.title,
            document_no=source.document_no,
            url=source.url,
            publish_date=source.publish_date,
            review_date=source.review_date,
            excerpt=source.excerpt,
            is_primary=bool(source.is_primary),
        ))
    for link in spec.links:
        db.add(KnowledgeRuleLink(
            rule_version_id=row.id,
            target_type=link.target_type,
            target_key=link.target_key,
        ))


def _resolve_supersedes(db, spec: RuleSpec, *, required: bool = True) -> int | None:
    """把 supersedes_version 解析成数据库行 id；只读对比时允许前版缺失。"""
    if spec.supersedes_version is None:
        return None
    previous = db.query(KnowledgeRule).filter(
        KnowledgeRule.rule_id == spec.rule_id,
        KnowledgeRule.version == spec.supersedes_version,
    ).first()
    if previous is None:
        if not required:
            return None
        raise CatalogError(
            f'{spec.rule_id}: supersedes_version={spec.supersedes_version} 不存在')
    return previous.id


def _has_active_successor(catalog: Catalog, spec: RuleSpec) -> bool:
    """判断目录中是否有指向该版本的 active 后继版本。"""
    return any(
        item.rule_id == spec.rule_id
        and item.version > spec.version
        and item.supersedes_version == spec.version
        and item.status == 'active'
        for item in catalog.rules
    )


def _upsert_gap(db, gap: GapSpec) -> str:
    """按目标 + scope_key 幂等写入显式缺口。"""
    row = db.query(KnowledgeRuleGap).filter(
        KnowledgeRuleGap.target_type == gap.target_type,
        KnowledgeRuleGap.target_key == gap.target_key,
        KnowledgeRuleGap.scope_key == gap.scope_key,
    ).first()
    content = {
        'scope': gap.scope,
        'account_id': gap.account_id,
        'reason': gap.reason,
        'status': gap.status,
        'source_note': gap.source_note,
    }
    if row is None:
        db.add(KnowledgeRuleGap(
            target_type=gap.target_type, target_key=gap.target_key,
            scope_key=gap.scope_key, **content,
        ))
        return 'inserted'
    if all(getattr(row, key) == value for key, value in content.items()):
        return 'unchanged'
    for key, value in content.items():
        setattr(row, key, value)
    row.updated_at = datetime.now()
    return 'updated'


def check_catalog(db, catalog: Catalog) -> list[str]:
    """只读对比 YAML 与数据库；返回差异清单，不写库。"""
    problems = []
    rules = db.query(KnowledgeRule).all()
    sources = db.query(KnowledgeRuleSource).all()
    links = db.query(KnowledgeRuleLink).all()
    source_map = {}
    for source in sources:
        source_map.setdefault(source.rule_version_id, []).append(source)
    link_map = {}
    for link in links:
        link_map.setdefault(link.rule_version_id, []).append(link)
    by_key = {(row.rule_id, row.version): row for row in rules}
    for spec in catalog.rules:
        row = by_key.get(spec.key)
        if row is None:
            problems.append(f'缺少规则版本 {spec.rule_id} v{spec.version}')
            continue
        supersedes_id = _resolve_supersedes(db, spec, required=False)
        missing_previous = (spec.supersedes_version is not None
                            and supersedes_id is None)
        if missing_previous:
            problems.append(
                f'{spec.rule_id} v{spec.version}: supersedes 版本 '
                f'{spec.supersedes_version} 不存在')
        problems.extend(f'{spec.rule_id} v{spec.version}: {item}'
                        for item in _diff(row, spec, source_map.get(row.id, []),
                                          link_map.get(row.id, []), supersedes_id,
                                          check_supersedes=not missing_previous))
    expected_keys = {spec.key for spec in catalog.rules}
    for row in rules:
        if row.status == KnowledgeRuleStatus.ACTIVE and (row.rule_id, row.version) not in expected_keys:
            problems.append(f'数据库多出 active 规则版本 {row.rule_id} v{row.version}')
    gap_rows = db.query(KnowledgeRuleGap).all()
    gap_map = {(gap.target_type, gap.target_key, gap.scope_key): gap for gap in gap_rows}
    expected_gap_keys = {
        (gap.target_type, gap.target_key, gap.scope_key) for gap in catalog.gaps
    }
    for gap in catalog.gaps:
        row = gap_map.get((gap.target_type, gap.target_key, gap.scope_key))
        if row is None:
            problems.append(f'缺少缺口 {gap.target_type}:{gap.target_key}')
        elif (row.reason, row.status, row.source_note) != (gap.reason, gap.status, gap.source_note):
            problems.append(f'缺口内容不一致 {gap.target_type}:{gap.target_key}')
    for key in gap_map:
        if key not in expected_gap_keys:
            problems.append(f'数据库多出缺口 {key[0]}:{key[1]} ({key[2]})')
    records = load_records(db)
    coverage = build_coverage(records, gap_rows)
    problems.extend(validate_coverage(coverage))
    return problems


def apply_catalog(db, catalog: Catalog) -> dict:
    """按 (rule_id, version) 升序 upsert；历史版本内容不一致时拒绝覆盖。"""
    counts = {
        'inserted': 0, 'updated': 0, 'unchanged': 0,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 0,
        'gaps_deleted': 0,
    }
    retired_ids = {
        row.rule_id for row in db.query(KnowledgeRule).filter(
            KnowledgeRule.status == 'retired').all()
    }
    for spec in sorted(catalog.rules, key=lambda item: (item.rule_id, item.version)):
        if spec.rule_id in retired_ids:
            existing = db.query(KnowledgeRule).filter(
                KnowledgeRule.rule_id == spec.rule_id,
                KnowledgeRule.version == spec.version,
            ).first()
            if existing is None or spec.status != 'retired':
                raise CatalogError(f'{spec.rule_id}: rule_id 已退役，不可复用')
        row = db.query(KnowledgeRule).filter(
            KnowledgeRule.rule_id == spec.rule_id,
            KnowledgeRule.version == spec.version,
        ).first()
        content = _rule_content(spec)
        if row is None:
            row = KnowledgeRule(
                rule_id=spec.rule_id, version=spec.version,
                supersedes_id=_resolve_supersedes(db, spec), **content,
            )
            db.add(row)
            db.flush()
            _replace_sources_links(db, row, spec)
            counts['inserted'] += 1
            continue
        existing_sources = db.query(KnowledgeRuleSource).filter(
            KnowledgeRuleSource.rule_version_id == row.id).all()
        existing_links = db.query(KnowledgeRuleLink).filter(
            KnowledgeRuleLink.rule_version_id == row.id).all()
        problems = _diff(row, spec, existing_sources, existing_links,
                         _resolve_supersedes(db, spec))
        if problems and row.status in (KnowledgeRuleStatus.ACTIVE, KnowledgeRuleStatus.SUPERSEDED, KnowledgeRuleStatus.RETIRED):
            closable = {'status 不一致', 'effective_to 不一致'}
            # 关闭 active 版本还多一项约定要求的摘卡差异（见下方分支注释）。
            closable_with_card_removal = closable | {'learning_card 不一致'}
            if (row.status == KnowledgeRuleStatus.ACTIVE and spec.status == KnowledgeRuleStatus.ACTIVE
                    and set(problems) == {'来源不一致'}
                    and _only_url_source_change(existing_sources, spec.sources)):
                _replace_sources_links(db, row, spec)
                row.updated_at = datetime.now()
                counts['updated'] += 1
                continue
            # 学习卡是后加的展示字段：只允许从空值补写一次，不改规则正文/来源；
            # 已有学习卡视为版本内容，继续受历史不可覆盖保护。
            if (set(problems) == {'learning_card 不一致'}
                    and not row.learning_card and spec.learning_card):
                row.learning_card = dict(spec.learning_card)
                row.updated_at = datetime.now()
                counts['updated'] += 1
                continue
            if row.status == KnowledgeRuleStatus.ACTIVE and spec.status in (KnowledgeRuleStatus.SUPERSEDED, KnowledgeRuleStatus.RETIRED):
                if set(problems) <= closable or (
                        # 关闭 active 版本时，「学习卡只挂 active 版本」的约定
                        # （tests/unit/test_knowledge_rules_37.py）要求把该版本的学习卡
                        # 摘掉：仅当差异只有 status/effective_to/learning_card 三项、
                        # 且目录里这条关闭版本确实未写学习卡时才放行。正文、来源、示例
                        # 等任何其它差异一律继续抛，摘卡不是改写版本的展示内容。
                        spec.learning_card is None
                        and set(problems) <= closable_with_card_removal):
                    row.status = spec.status
                    row.effective_to = spec.effective_to
                    if spec.learning_card is None:
                        row.learning_card = None
                    row.updated_at = datetime.now()
                    counts['updated'] += 1
                    continue
                # 首次升级允许修正旧 active 内容并同时交给 active 后继版本；
                # 关闭后该版本仍受历史内容保护。
                if _has_active_successor(catalog, spec):
                    for key, value in content.items():
                        setattr(row, key, value)
                    row.supersedes_id = _resolve_supersedes(db, spec)
                    row.updated_at = datetime.now()
                    _replace_sources_links(db, row, spec)
                    row.status = spec.status
                    row.effective_to = spec.effective_to
                    counts['updated'] += 1
                    continue
            raise CatalogError(
                f'{spec.rule_id} v{spec.version} 是 {row.status} 版本，禁止覆盖：'
                + '；'.join(problems) + '；请新增 version')
        if not problems:
            counts['unchanged'] += 1
            continue
        for key, value in content.items():
            setattr(row, key, value)
        row.supersedes_id = _resolve_supersedes(db, spec)
        row.updated_at = datetime.now()
        _replace_sources_links(db, row, spec)
        counts['updated'] += 1
    for gap in catalog.gaps:
        result = _upsert_gap(db, gap)
        counts[f'gaps_{result}'] += 1
    expected_gap_keys = {
        (gap.target_type, gap.target_key, gap.scope_key) for gap in catalog.gaps
    }
    for row in db.query(KnowledgeRuleGap).all():
        key = (row.target_type, row.target_key, row.scope_key)
        if key not in expected_gap_keys:
            db.delete(row)
            counts['gaps_deleted'] += 1
    db.flush()
    problems = check_catalog(db, catalog)
    if problems:
        raise CatalogError('写入后校验失败：' + '；'.join(problems))
    return counts
