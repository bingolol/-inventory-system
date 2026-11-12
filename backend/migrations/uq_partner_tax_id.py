"""客户/供应商税号唯一性约束迁移。

口径：
- 税号选填；填了就必须同账本唯一。
- 空串/NULL 不参与唯一索引（SQLite 期望行为），所以用部分唯一索引：
  (account_id, tax_id) WHERE tax_id IS NOT NULL AND tax_id <> ''
- 写入前归一化（NFKC、去所有空白、大写）；存量非归一化或重复先停下报告。
- 名称不做唯一；重名创建由应用层要求显式确认，不在本迁移里加索引。

回滚只删除唯一索引，保留 tax_id 列与已录入数据，避免回滚造成业务数据丢失。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from utils import normalize_business_key

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_partner_tax_id"
TITLE = "客户/供应商税号同账本唯一"
TABLE = "suppliers,customers"

_TABLES = (
    ("suppliers", "uix_account_supplier_tax_id", "供应商"),
    ("customers", "uix_account_customer_tax_id", "客户"),
)


def normalize_tax_id(value) -> str:
    """统一复用 utils.normalize_business_key，避免迁移与应用层归一化漂移。"""
    return normalize_business_key(value)


def _index_names(engine, table: str) -> set[str]:
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def _table_state(engine, table: str, index_name: str, label: str) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(table):
        return {"table": table, "label": label, "table_exists": False,
                "has_index": False, "blocked": False, "blockers": []}
    columns = {column["name"] for column in inspector.get_columns(table)}
    has_tax_id = "tax_id" in columns
    has_index = index_name in _index_names(engine, table)
    if not has_tax_id:
        return {"table": table, "label": label, "table_exists": True,
                "has_tax_id": False, "has_index": has_index,
                "blocked": False, "blockers": []}

    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(
            f"SELECT id, account_id, name, tax_id FROM {table} "
            "WHERE tax_id IS NOT NULL AND tax_id <> '' ORDER BY id"
        ))]

    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        groups.setdefault((row["account_id"], normalize_tax_id(row["tax_id"])), []).append(row)
    duplicates = []
    for (account_id, tax_id), members in groups.items():
        if len(members) > 1:
            duplicates.append({
                "account_id": account_id,
                "normalized_tax_id": tax_id,
                "ids": [member["id"] for member in members],
                "names": [member["name"] for member in members],
                "raw_tax_ids": [member["tax_id"] for member in members],
            })
    non_normalized = [{"id": row["id"], "account_id": row["account_id"],
                       "name": row["name"], "tax_id": row["tax_id"],
                       "normalized": normalize_tax_id(row["tax_id"])}
                      for row in rows if row["tax_id"] != normalize_tax_id(row["tax_id"])]

    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_tax_id", "groups": duplicates[:20],
                         "total": len(duplicates)})
    if non_normalized:
        blockers.append({"type": "non_normalized_tax_id", "rows": non_normalized[:20],
                         "total": len(non_normalized)})
    return {
        "table": table,
        "label": label,
        "table_exists": True,
        "has_tax_id": True,
        "has_index": has_index,
        "total_with_tax_id": len(rows),
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def check(engine) -> dict:
    tables = [_table_state(engine, table, index_name, label)
              for table, index_name, label in _TABLES]
    existing = [state for state in tables if state.get("table_exists")]
    return {
        "tables": tables,
        "needs_migration": any(
            state.get("table_exists") and (not state.get("has_index") or not state.get("has_tax_id"))
            for state in existing
        ),
        "blocked": any(state.get("blocked") for state in tables),
        "blockers": [blocker for state in tables for blocker in state.get("blockers", [])],
    }


def _plan(engine) -> list[str]:
    statements = []
    for table, index_name, _label in _TABLES:
        inspector = inspect(engine)
        if not inspector.has_table(table):
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "tax_id" not in columns:
            # 不写列级 DEFAULT ''：新库由 ORM 的 Python 默认填空串，升级库若带
            # DEFAULT '' 会让裸 SQL 插入的语义与新库不一致；存量行留 NULL，
            # 由部分唯一索引的 tax_id <> '' 条件自然排除。
            statements.append(f"ALTER TABLE {table} ADD COLUMN tax_id VARCHAR(50)")
        statements.append(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
            f"ON {table} (account_id, tax_id) "
            "WHERE tax_id IS NOT NULL AND tax_id <> ''"
        )
    return statements


def apply(engine, dry_run: bool) -> dict:
    before = check(engine)
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])
    if not before["needs_migration"]:
        return {"result": "already_applied", "before": before}

    plan = _plan(engine)
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    with engine.connect() as conn:
        for statement in plan:
            conn.execute(text(statement))
        conn.commit()
    after = check(engine)
    if after["blocked"] or after["needs_migration"]:
        raise RuntimeError(f"{KEY} 应用后校验未通过: {after}")
    return {"result": "applied", "before": before, "plan": plan, "after": after}


def rollback(engine, dry_run: bool) -> dict:
    before = check(engine)
    statements = []
    for table, index_name, _label in _TABLES:
        if inspect(engine).has_table(table) and index_name in _index_names(engine, table):
            statements.append(f"DROP INDEX IF EXISTS {index_name}")
    if not statements:
        return {"result": "already_rolled_back", "before": before}
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": statements}
    with engine.connect() as conn:
        for statement in statements:
            conn.execute(text(statement))
        conn.commit()
    return {"result": "rolled_back", "before": before, "plan": statements,
            "after": check(engine)}


def run(engine, Base=None) -> dict:
    """启动时幂等应用；有存量税号冲突会抛 ConstraintConflict 让启动失败并给出明细。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
