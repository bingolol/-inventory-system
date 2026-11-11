"""蓝票同票同商品唯一迁移：部分唯一索引（红票行不受限）。

口径：
- 蓝票行（original_invoice_item_id IS NULL）同一张发票内商品唯一；
- 红票行带原票行 ID，不参与本索引——红票多行分别冲不同蓝票行必须继续放行；
- 红冲迁移已移除旧的整表唯一索引 uix_invoice_item_product，本迁移用部分索引
  把「蓝票重复商品」的拦截下沉到 DB，不恢复会误伤红票的整表唯一。

存量先扫后迁：仅扫蓝票行（original_invoice_item_id IS NULL）的
(invoice_id, product_id) 重复；发现冲突停下报告，不改写任何业务数据。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_invoice_blue_product"
TITLE = "蓝票同票同商品唯一（红票行不受限）"
TABLE = "invoice_items"
INDEX_NAME = "uq_invoice_items_blue_product"
INDEX_SQL = (
    f"CREATE UNIQUE INDEX {INDEX_NAME} "
    "ON invoice_items (invoice_id, product_id) "
    "WHERE original_invoice_item_id IS NULL"
)
DROP_SQL = f"DROP INDEX {INDEX_NAME}"


def _has_index(engine) -> bool:
    for item in inspect(engine).get_indexes(TABLE):
        if item.get("name") != INDEX_NAME:
            continue
        unique = bool(item.get("unique"))
        columns = list(item.get("column_names") or [])
        where = (item.get("dialect_options") or {}).get("sqlite_where")
        where_text = (str(where) if where is not None else "").replace(" ", "").lower()
        if unique and columns == ["invoice_id", "product_id"] and "original_invoice_item_idisnull" in where_text:
            return True
    return False


def _duplicates(engine) -> list[dict]:
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT invoice_id, product_id, COUNT(*) AS cnt, GROUP_CONCAT(id) AS ids "
            "FROM invoice_items WHERE original_invoice_item_id IS NULL "
            "GROUP BY invoice_id, product_id HAVING COUNT(*) > 1"
        ))
        return [
            {"invoice_id": row.invoice_id, "product_id": row.product_id,
             "count": row.cnt, "invoice_item_ids": row.ids}
            for row in result
        ]


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "blocked": False, "needs_migration": False,
                "blockers": [], "detail": "invoice_items 表不存在"}

    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if "original_invoice_item_id" not in columns:
        return {
            "table_exists": True,
            "has_original_invoice_item_id": False,
            "has_blue_product_index": False,
            "needs_migration": False,
            "blocked": False,
            "blockers": [],
            "detail": "invoice_items 缺 original_invoice_item_id；请先运行 invoice_red_lines 迁移",
        }

    has_index = _has_index(engine)
    duplicates = _duplicates(engine)
    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_blue_product", "groups": duplicates[:20],
                         "total": len(duplicates)})
    return {
        "table_exists": True,
        "has_blue_product_index": has_index,
        "needs_migration": not has_index,
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def apply(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "invoice_items 表不存在"}
    if before.get("has_original_invoice_item_id") is False:
        return {"result": "skipped", "reason": before["detail"]}
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])
    if not before["needs_migration"]:
        return {"result": "already_applied", "before": before}

    plan = [INDEX_SQL]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    with engine.begin() as conn:
        conn.execute(text(INDEX_SQL))
    after = check(engine)
    if after["blocked"] or after["needs_migration"]:
        raise RuntimeError(f"{KEY} 应用后校验未通过: {after}")
    return {"result": "applied", "before": before, "plan": plan, "after": after}


def rollback(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "invoice_items 表不存在"}
    if before.get("has_original_invoice_item_id") is False:
        return {"result": "skipped", "reason": before["detail"]}
    if not before["has_blue_product_index"]:
        return {"result": "already_rolled_back", "before": before}

    plan = [DROP_SQL]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    with engine.begin() as conn:
        conn.execute(text(DROP_SQL))
    return {"result": "rolled_back", "before": before, "plan": plan,
            "after": check(engine)}


def run(engine, Base=None) -> dict:
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
