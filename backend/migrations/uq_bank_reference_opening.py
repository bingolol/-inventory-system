"""银行流水号/期初日期唯一性迁移（冲红后可重录）。

口径：
- 银行流水：同账本+同银行账户下，未冲红流水的 reference_no 唯一；
  冲红后（is_reversed=1）同号可重录。空串/纯空白不参与唯一。
- 期初余额：同账本同 date_l1 只允许一条未冲红记录；
  冲红后同日期可重录。
- “允许重录”和“未冲红不得重号”由同一条部分唯一索引表达，不靠应用层判断，
  避免并发下插进两条未冲红重号。
- 存量重复先停下报告，不改写业务数据。

回滚只删除两条唯一索引，不删列、不删除任何业务行；冲红标记列保留，
避免丢失数据版本信息。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_bank_reference_opening"
TITLE = "银行流水号与期初日期未冲红唯一"
TABLE = "bank_transactions,opening_balances"

BANK_TABLE = "bank_transactions"
BANK_INDEX = "uq_bank_transactions_account_ref_active"
OB_TABLE = "opening_balances"
OB_INDEX = "uq_opening_balances_account_date_active"


def _columns(engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


def _index_names(engine, table: str) -> set[str]:
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def _bank_state(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(BANK_TABLE):
        return {"table": BANK_TABLE, "table_exists": False, "blocked": False,
                "blockers": [], "needs_migration": True, "has_index": False}
    columns = _columns(engine, BANK_TABLE)
    has_index = BANK_INDEX in _index_names(engine, BANK_TABLE)
    if "is_reversed" not in columns:
        return {"table": BANK_TABLE, "table_exists": True, "has_is_reversed": False,
                "has_index": has_index, "needs_migration": True,
                "blocked": False, "blockers": []}
    with engine.connect() as conn:
        duplicates = [dict(row._mapping) for row in conn.execute(text(
            "SELECT account_id, bank_account_id, reference_no, COUNT(*) AS cnt, "
            "GROUP_CONCAT(id) AS ids FROM bank_transactions "
            "WHERE is_reversed = 0 AND reference_no IS NOT NULL "
            "AND trim(reference_no) <> '' "
            "GROUP BY account_id, bank_account_id, reference_no "
            "HAVING COUNT(*) > 1"
        ))]
    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_bank_reference",
                         "groups": duplicates[:20], "total": len(duplicates)})
    return {"table": BANK_TABLE, "table_exists": True, "has_is_reversed": True,
            "has_index": has_index, "needs_migration": not has_index,
            "blocked": bool(blockers), "blockers": blockers}


def _opening_state(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(OB_TABLE):
        return {"table": OB_TABLE, "table_exists": False, "blocked": False,
                "blockers": [], "needs_migration": True, "has_index": False}
    columns = _columns(engine, OB_TABLE)
    has_index = OB_INDEX in _index_names(engine, OB_TABLE)
    if "is_reversed" not in columns:
        return {"table": OB_TABLE, "table_exists": True, "has_is_reversed": False,
                "has_index": has_index, "needs_migration": True,
                "blocked": False, "blockers": []}
    with engine.connect() as conn:
        duplicates = [dict(row._mapping) for row in conn.execute(text(
            "SELECT account_id, date_l1, COUNT(*) AS cnt, GROUP_CONCAT(id) AS ids "
            "FROM opening_balances WHERE is_reversed = 0 "
            "GROUP BY account_id, date_l1 HAVING COUNT(*) > 1"
        ))]
    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_opening_date",
                         "groups": duplicates[:20], "total": len(duplicates)})
    return {"table": OB_TABLE, "table_exists": True, "has_is_reversed": True,
            "has_index": has_index, "needs_migration": not has_index,
            "blocked": bool(blockers), "blockers": blockers}


def check(engine) -> dict:
    states = [_bank_state(engine), _opening_state(engine)]
    return {
        "tables": states,
        "needs_migration": any(state["needs_migration"] for state in states),
        "blocked": any(state["blocked"] for state in states),
        "blockers": [blocker for state in states for blocker in state["blockers"]],
    }


def _plan(engine) -> list[str]:
    statements = []
    inspector = inspect(engine)
    if inspector.has_table(BANK_TABLE):
        columns = _columns(engine, BANK_TABLE)
        if "is_reversed" not in columns:
            statements.append(
                f"ALTER TABLE {BANK_TABLE} ADD COLUMN is_reversed BOOLEAN DEFAULT 0")
        if "reversed_at" not in columns:
            statements.append(
                f"ALTER TABLE {BANK_TABLE} ADD COLUMN reversed_at DATETIME")
        statements.append(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {BANK_INDEX} "
            f"ON {BANK_TABLE} (account_id, bank_account_id, reference_no) "
            "WHERE is_reversed = 0 AND reference_no IS NOT NULL "
            "AND trim(reference_no) <> ''")
    if inspector.has_table(OB_TABLE):
        statements.append(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {OB_INDEX} "
            f"ON {OB_TABLE} (account_id, date_l1) WHERE is_reversed = 0")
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
    if inspect(engine).has_table(BANK_TABLE) and BANK_INDEX in _index_names(engine, BANK_TABLE):
        statements.append(f"DROP INDEX IF EXISTS {BANK_INDEX}")
    if inspect(engine).has_table(OB_TABLE) and OB_INDEX in _index_names(engine, OB_TABLE):
        statements.append(f"DROP INDEX IF EXISTS {OB_INDEX}")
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
    """启动时幂等应用；存量未冲红重号/同日期重复会抛 ConstraintConflict 阻断启动。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
