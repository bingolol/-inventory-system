"""幂等 seed：按 rule_id 新增或更新；目录已移除的规则降级为 deprecated，不删除。"""
from datetime import datetime

from models_knowledge import KnowledgeRule
from knowledge.spec import (
    STATUS_ACTIVE, STATUS_DEPRECATED, CatalogError, RuleSpec, scope_key,
    validate_catalog,
)


def _same(row: KnowledgeRule, columns: dict) -> bool:
    """比较 ORM 行与目录列是否一致。"""
    return all(getattr(row, key) == value for key, value in columns.items())


def validate_db(db, specs: list[RuleSpec]) -> None:
    """校验数据库规则与目录一致且 active scope 唯一。"""
    rows = db.query(KnowledgeRule).all()
    by_id = {}
    scopes = {}
    for row in rows:
        if row.rule_id in by_id:
            raise CatalogError(f'数据库规则编号重复: {row.rule_id}')
        by_id[row.rule_id] = row
        if row.status != STATUS_ACTIVE:
            continue
        # 税种允许同一 tax_type 下多条规则；报表行/科目必须一行一条。
        if row.category not in ('report_line', 'account'):
            continue
        key = (row.category, scope_key(row.applies_to or {}))
        if key in scopes:
            raise CatalogError(
                f'数据库同一适用范围有多条 active 规则: '
                f'{scopes[key].rule_id} / {row.rule_id} ({row.applies_to})')
        scopes[key] = row

    missing = [spec.rule_id for spec in specs if spec.rule_id not in by_id]
    if missing:
        raise CatalogError(f'数据库缺少规则: {missing}')


def seed_rules(db, specs: list[RuleSpec]) -> dict:
    """写入目录；重复执行结果一致，内容变化时 version 递增。"""
    specs = validate_catalog(specs)
    catalog_ids = {spec.rule_id for spec in specs}
    existing = {row.rule_id: row for row in db.query(KnowledgeRule).all()}

    inserted = updated = unchanged = deprecated = 0
    for spec in specs:
        columns = spec.to_columns()
        row = existing.get(spec.rule_id)
        if row is None:
            db.add(KnowledgeRule(
                rule_id=spec.rule_id, version=spec.version, **columns))
            inserted += 1
            continue
        if _same(row, columns):
            unchanged += 1
            continue
        for key, value in columns.items():
            setattr(row, key, value)
        row.version = max((row.version or 0) + 1, spec.version)
        row.updated_at = datetime.now()
        updated += 1

    for rule_id, row in existing.items():
        if rule_id in catalog_ids or row.status == STATUS_DEPRECATED:
            continue
        row.status = STATUS_DEPRECATED
        row.gap_reason = (row.gap_reason or '') or '目录已移除，保留历史规则但不再作为现行依据'
        row.updated_at = datetime.now()
        deprecated += 1

    db.flush()
    validate_db(db, specs)
    return {
        'inserted': inserted,
        'updated': updated,
        'unchanged': unchanged,
        'deprecated': deprecated,
        'total': len(specs),
    }
