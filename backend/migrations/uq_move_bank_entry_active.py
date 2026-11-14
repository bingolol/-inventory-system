"""银行流水利息/手续费凭证按流水唯一（「一流水一凭证」DB 层兜底）。

口径：
- 凭证 source_type='bank_entry'（语义=「来源是一条银行流水」，与 CreateBankEntry
  同源，红冲路径 reversal_ops 按 'bank_entry' 查凭证才兼容双冲）+ source_id=流水id；
  move_type 固定为 'bank_fee_entry'（seam 落的凭证类型）。
- 部分唯一索引：(source_type, source_id) WHERE source_type='bank_entry' AND
  is_reversal=0。同一流水至多一张正向利息/手续费凭证，并发/直写绕过应用层
  query-then-insert 时由 DB 拦截；冲红凭证 is_reversal=1 不在索引内，可与原凭证
  同键共存（红冲双冲）；对账引擎凭证用 'bank_fee_entry'+调节项id，另一个键空间。
- 同键已存在的正向凭证由 post_journal 内置幂等返回（finance_integration），本索引
  只兜「两个事务同时通过守卫」的并发窗口。

存量先扫后迁（审计口径）：
- CreateBankEntry 每次调用都新建流水、一笔流水一张凭证，对账键空间隔离，
  存量库理论上无同流水双凭证；若审计发现冲突即阻断启动，停下人工核对，不改写数据。

回滚只删除唯一索引，不动任何业务数据。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_move_bank_entry_active"
TITLE = "银行流水利息/手续费凭证按流水唯一（一流水一凭证 DB 兜底）"
TABLE = "account_moves"
INDEX_NAME = "uq_account_moves_bank_entry_active"
INDEX_WHERE = "source_type = 'bank_entry' AND is_reversal = 0"
INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
    f"ON {TABLE} (source_type, source_id) "
    f"WHERE {INDEX_WHERE}"
)
DROP_SQL = f"DROP INDEX IF EXISTS {INDEX_NAME}"

# 同流水多张正向利息/手续费凭证即冲突；冲红凭证（is_reversal=1）与对账键空间不参与
_DUPLICATE_SQL = f"""
SELECT source_id, COUNT(*) AS cnt, GROUP_CONCAT(id) AS move_ids
FROM {TABLE}
WHERE source_type = 'bank_entry' AND is_reversal = 0
GROUP BY source_id HAVING COUNT(*) > 1
"""


def _has_index(engine) -> bool:
    for item in inspect(engine).get_indexes(TABLE):
        if item.get("name") != INDEX_NAME:
            continue
        columns = list(item.get("column_names") or [])
        where = (item.get("dialect_options") or {}).get("sqlite_where")
        where_text = (str(where) if where is not None else "").replace(" ", "").lower()
        return (bool(item.get("unique")) and columns == ["source_type", "source_id"]
                and "source_type='bank_entry'" in where_text
                and "is_reversal=0" in where_text)
    return False


def _duplicate_groups(engine) -> list[dict]:
    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(_DUPLICATE_SQL))]
    return [
        {"source_id": row["source_id"], "count": row["cnt"], "move_ids": row["move_ids"]}
        for row in rows
    ]


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "needs_migration": True,
                "blocked": False, "blockers": []}
    has_index = _has_index(engine)
    blockers = []
    duplicates = _duplicate_groups(engine)
    if duplicates:
        blockers.append({"type": "duplicate_bank_entry_journal",
                         "groups": duplicates[:20], "total": len(duplicates)})
    return {
        "table_exists": True,
        "has_index": has_index,
        "needs_migration": not has_index,
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def apply(engine, dry_run: bool) -> dict:
    before = check(engine)
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])
    if not before["needs_migration"]:
        return {"result": "already_applied", "before": before}

    plan = [INDEX_SQL]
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
    if not inspect(engine).has_table(TABLE) or INDEX_NAME not in {
            item.get("name") for item in inspect(engine).get_indexes(TABLE)}:
        return {"result": "already_rolled_back", "before": before}
    statements = [DROP_SQL]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": statements}
    with engine.connect() as conn:
        for statement in statements:
            conn.execute(text(statement))
        conn.commit()
    return {"result": "rolled_back", "before": before, "plan": statements,
            "after": check(engine)}


def run(engine, Base=None) -> dict:
    """启动时幂等应用；存量同流水双凭证会抛 ConstraintConflict 让启动失败并给出明细。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
