"""周期费用计划幂等键唯一性约束迁移。

口径：
- request_id 选填；填了就必须同账本唯一，跨账套互不干扰。
- 空串/NULL 不参与唯一索引，用部分唯一索引 (account_id, request_id)
  WHERE request_id IS NOT NULL AND request_id <> ''。
- 同号同载荷在应用层重放首次结果；同号不同载荷拒绝，不静默新建。
- 存量重复先停下报告，不改写业务数据。

回滚只删除唯一索引，保留列与已录入数据，避免回滚造成业务数据丢失。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_recurring_plan_request_id"
TITLE = "周期费用计划幂等键同账本唯一"
TABLE = "recurring_expense_plans"
INDEX_NAME = "uq_recurring_expense_plans_account_request_id"
REQUIRED_COLUMNS = ("request_id", "created_by", "payload_fingerprint")
COLUMN_DDL = {
    "request_id": "VARCHAR(100)",
    "created_by": "VARCHAR(100)",
    "payload_fingerprint": "VARCHAR(64)",
}


def _index_names(engine, table: str) -> set[str]:
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def _duplicates(engine) -> tuple[int, list[dict]]:
    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(
            "SELECT id, account_id, request_id FROM recurring_expense_plans "
            "WHERE request_id IS NOT NULL AND request_id <> '' ORDER BY id"
        ))]
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        groups.setdefault((row["account_id"], row["request_id"]), []).append(row)
    duplicates = [
        {"account_id": account_id, "request_id": request_id,
         "ids": [member["id"] for member in members]}
        for (account_id, request_id), members in groups.items()
        if len(members) > 1
    ]
    return len(rows), duplicates


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "needs_migration": True,
                "blocked": False, "blockers": []}
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    has_index = INDEX_NAME in _index_names(engine, TABLE)
    if "request_id" not in columns:
        return {"table_exists": True, "has_column": False, "has_index": has_index,
                "needs_migration": True, "blocked": False, "blockers": []}

    total, duplicates = _duplicates(engine)
    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_request_id",
                         "groups": duplicates[:20], "total": len(duplicates)})
    return {
        "table_exists": True,
        "has_column": True,
        "has_index": has_index,
        "total_with_request_id": total,
        "needs_migration": not has_index or not all(
            name in columns for name in REQUIRED_COLUMNS),
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def _plan(engine) -> list[str]:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return []
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    statements = []
    for name in REQUIRED_COLUMNS:
        if name not in columns:
            statements.append(
                f"ALTER TABLE {TABLE} ADD COLUMN {name} {COLUMN_DDL[name]}"
            )
    statements.append(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
        f"ON {TABLE} (account_id, request_id) "
        "WHERE request_id IS NOT NULL AND request_id <> ''"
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
    if not inspect(engine).has_table(TABLE) or INDEX_NAME not in _index_names(engine, TABLE):
        return {"result": "already_rolled_back", "before": before}
    statements = [f"DROP INDEX IF EXISTS {INDEX_NAME}"]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": statements}

    with engine.connect() as conn:
        for statement in statements:
            conn.execute(text(statement))
        conn.commit()
    return {"result": "rolled_back", "before": before, "plan": statements,
            "after": check(engine)}


def run(engine, Base=None) -> dict:
    """启动时幂等应用；存量 request_id 冲突会抛 ConstraintConflict 让启动失败并给出明细。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
