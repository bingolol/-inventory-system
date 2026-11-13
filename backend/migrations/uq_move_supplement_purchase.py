"""补账凭证按采购单唯一（「一单一补账」DB 层兜底，#331）。

口径：
- AccountMove.purchase_order_ref 选填；purchase_invoice_supplement 凭证落采购单 ID，
  其他凭证与冲红凭证（reverse_journal 自建 source，不带该键）为 NULL，不参与唯一索引。
- 部分唯一索引：(source_type, purchase_order_ref) WHERE purchase_order_ref IS NOT NULL；
  同一采购单至多一张正向补账凭证，并发/直写绕过应用层 query-then-insert 时由 DB 拦截。
- 「该采购单是否已补账」的应用层判据在 services.purchase_invoice_supplement.
  supplement_voucher_invoice（经发票关联回查），与本索引的引用列同一事实来源。

存量先扫后迁（审计口径）：
- 未回填的存量补账凭证经发票关联推导采购单，同一采购单推导出 ≥2 张正向补账凭证
  即冲突——停下报告，不改写业务数据；先跑 scripts/backfill_move_purchase_order_ref.py
  审计/回填，回填后冲突自然暴露在同一引用列上。

回滚只删除唯一索引，保留 purchase_order_ref 列与已回填数据，避免回滚造成业务数据丢失。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_move_supplement_purchase"
TITLE = "补账凭证按采购单唯一（一单一补账 DB 兜底）"
TABLE = "account_moves"
COLUMN = "purchase_order_ref"
INDEX_NAME = "uq_account_moves_supplement_purchase"
INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
    f"ON {TABLE} (source_type, {COLUMN}) "
    f"WHERE {COLUMN} IS NOT NULL"
)
DROP_SQL = f"DROP INDEX IF EXISTS {INDEX_NAME}"

# 正向补账凭证（COALESCE 兜住 is_reversal 为 NULL 的手工行）经发票关联推导采购单；
# 冲红凭证与未关联采购单的补账凭证不参与推导
_DERIVE_SQL = f"""
SELECT COALESCE(m.{COLUMN}, inv.related_order_id) AS po_ref,
       COUNT(*) AS cnt, GROUP_CONCAT(m.id) AS move_ids
FROM {TABLE} m
JOIN invoices inv ON inv.id = m.source_id
WHERE m.source_type = 'purchase_invoice_supplement'
  AND COALESCE(m.is_reversal, 0) = 0
  AND inv.related_order_type = 'purchase_order'
  AND inv.related_order_id IS NOT NULL
GROUP BY po_ref HAVING COUNT(*) > 1
"""


def _has_column(engine) -> bool:
    return COLUMN in {c["name"] for c in inspect(engine).get_columns(TABLE)}


def _has_index(engine) -> bool:
    for item in inspect(engine).get_indexes(TABLE):
        if item.get("name") != INDEX_NAME:
            continue
        columns = list(item.get("column_names") or [])
        where = (item.get("dialect_options") or {}).get("sqlite_where")
        where_text = (str(where) if where is not None else "").replace(" ", "").lower()
        if bool(item.get("unique")) and columns == ["source_type", COLUMN] \
                and f"{COLUMN}isnotnull" in where_text:
            return True
    return False


def _duplicate_groups(engine) -> list[dict]:
    """按有效采购单引用分组找重复：已回填行用引用列，未回填行经发票关联推导。"""
    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(_DERIVE_SQL))]
    return [
        {"purchase_order_ref": row["po_ref"], "count": row["cnt"],
         "move_ids": row["move_ids"]}
        for row in rows
    ]


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "needs_migration": True,
                "blocked": False, "blockers": []}
    has_column = _has_column(engine)
    has_index = _has_index(engine)
    if not has_column:
        return {"table_exists": True, "has_column": False, "has_index": False,
                "needs_migration": True, "blocked": False, "blockers": []}
    blockers = []
    duplicates = _duplicate_groups(engine)
    if duplicates:
        blockers.append({"type": "duplicate_purchase_supplement",
                         "groups": duplicates[:20], "total": len(duplicates)})
    return {
        "table_exists": True,
        "has_column": True,
        "has_index": has_index,
        "needs_migration": not has_index,
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def audit_backfill(engine) -> dict:
    """存量回填审计（不改写）：列出待回填行与冲突组。

    待回填 = 正向补账凭证、引用列为 NULL、经发票关联可推导采购单。
    冲突 = 推导后同一采购单 ≥2 张正向补账凭证；冲突时回填必须停下，
    由人工核对哪一张是真补账，脚本不代选。
    """
    if not inspect(engine).has_table(TABLE) or not _has_column(engine):
        return {"table_exists": False, "rows": [], "conflicts": []}
    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(
            f"SELECT m.id AS move_id, m.source_id AS invoice_id, inv.invoice_no, "
            f"inv.related_order_id AS purchase_order_id "
            f"FROM {TABLE} m JOIN invoices inv ON inv.id = m.source_id "
            f"WHERE m.source_type = 'purchase_invoice_supplement' "
            f"AND COALESCE(m.is_reversal, 0) = 0 AND m.{COLUMN} IS NULL "
            f"AND inv.related_order_type = 'purchase_order' "
            f"AND inv.related_order_id IS NOT NULL ORDER BY m.id"
        ))]
    return {"table_exists": True, "rows": rows,
            "conflicts": _duplicate_groups(engine)}


def apply_backfill(engine) -> int:
    """执行存量回填：按审计口径逐行落采购单引用，返回回填行数。

    冲突未清时不回填（审计口径：不改写有歧义的业务数据）。
    """
    audit = audit_backfill(engine)
    if not audit.get("table_exists"):
        return 0
    if audit["conflicts"]:
        raise ConstraintConflict(KEY, {"type": "duplicate_purchase_supplement",
                                       "groups": audit["conflicts"][:20],
                                       "total": len(audit["conflicts"])})
    if not audit["rows"]:
        return 0
    with engine.begin() as conn:
        for row in audit["rows"]:
            conn.execute(text(
                f"UPDATE {TABLE} SET {COLUMN} = :po WHERE id = :mid"
            ), {"po": row["purchase_order_id"], "mid": row["move_id"]})
    return len(audit["rows"])


def _plan(engine) -> list[str]:
    statements = []
    if not _has_column(engine):
        statements.append(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} INTEGER")
    statements.append(INDEX_SQL)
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
    """启动时幂等应用；存量同单双补账凭证会抛 ConstraintConflict 让启动失败并给出明细。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
