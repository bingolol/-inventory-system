"""商品 SKU 唯一性约束迁移：sku NOT NULL + UNIQUE(account_id, sku) + CHECK(trim(sku) <> '')。

口径：
- SKU 同账本必填且唯一；SQLite 的 NULL 不参与唯一索引，所以必须真 NOT NULL。
- NOT NULL 只挡 NULL；裸 SQL 仍可写空串，故加 CHECK 兜底（trim 后非空）。
- 写入前统一归一化（NFKC、去所有空白、大写）；存量数据必须先扫后迁：
  空 SKU、归一化后重复、未归一化（含小写/空白/全角）都视为冲突，迁移停下报告，
  不自动改写任何业务数据。
- 商品名不做唯一；重名只由应用层给提示，不在此迁移。

SQLite 不支持 ALTER COLUMN / DROP CONSTRAINT，改 NOT NULL 与加表级唯一约束都要重建表。
"""
from __future__ import annotations

import re
import unicodedata

from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_products_sku"
TITLE = "商品 SKU 同账本必填且唯一"
TABLE = "products"
NEW_TABLE = "products_uq_new"
OLD_TABLE = "products_uq_old"
_SKU_CHECK_NAME = "ck_products_sku_not_blank"

_WHITESPACE = re.compile(r"[\s\u3000]+")


def normalize_sku(value) -> str:
    if value is None:
        return ""
    return _WHITESPACE.sub("", unicodedata.normalize("NFKC", str(value))).upper()


def _rows(engine) -> list[dict]:
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT id, account_id, name, sku FROM products ORDER BY id"
        ))
        return [dict(row._mapping) for row in result]


def _sku_check_constraints(engine) -> list[dict]:
    """识别 ck_products_sku_not_blank；按名称或表达式匹配，兼容旧库约束名缺失。"""
    found = []
    for item in inspect(engine).get_check_constraints(TABLE):
        sqltext = (item.get("sqltext") or "").replace(" ", "").lower()
        if item.get("name") == _SKU_CHECK_NAME or "trim(sku)<>''" in sqltext:
            found.append({"name": item.get("name"), "sqltext": item.get("sqltext")})
    return found


def _unique_sku_indexes(engine) -> list[dict]:
    inspector = inspect(engine)
    found = []
    for item in inspector.get_indexes(TABLE):
        if item.get("unique") and list(item.get("column_names") or []) == ["account_id", "sku"]:
            found.append({"name": item.get("name"), "origin": "index"})
    for item in inspector.get_unique_constraints(TABLE):
        if list(item.get("column_names") or []) == ["account_id", "sku"]:
            found.append({"name": item.get("name"), "origin": "constraint"})
    return found


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "blocked": False, "needs_migration": False,
                "blockers": [], "detail": "products 表不存在"}

    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    sku_not_null = columns.get("sku", {}).get("nullable") is False
    unique_indexes = _unique_sku_indexes(engine)
    sku_not_blank_check = _sku_check_constraints(engine)
    rows = _rows(engine)

    empty = [{"id": row["id"], "account_id": row["account_id"], "name": row["name"]}
             for row in rows if not (row["sku"] or "").strip()]

    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if (row["sku"] or "").strip():
            groups.setdefault((row["account_id"], normalize_sku(row["sku"])), []).append(row)
    duplicates = []
    for (account_id, sku), members in groups.items():
        if len(members) > 1:
            duplicates.append({
                "account_id": account_id,
                "normalized_sku": sku,
                "product_ids": [member["id"] for member in members],
                "names": [member["name"] for member in members],
                "raw_skus": [member["sku"] for member in members],
            })

    non_normalized = [{"id": row["id"], "account_id": row["account_id"],
                       "name": row["name"], "sku": row["sku"],
                       "normalized": normalize_sku(row["sku"])}
                      for row in rows if row["sku"] and row["sku"] != normalize_sku(row["sku"])]

    blockers = []
    if empty:
        blockers.append({"type": "empty_sku", "rows": empty[:20], "total": len(empty)})
    if duplicates:
        blockers.append({"type": "duplicate_sku", "groups": duplicates[:20],
                         "total": len(duplicates)})
    if non_normalized:
        blockers.append({"type": "non_normalized_sku", "rows": non_normalized[:20],
                         "total": len(non_normalized)})

    needs_migration = not sku_not_null or not unique_indexes or not sku_not_blank_check
    return {
        "table_exists": True,
        "total_rows": len(rows),
        "sku_not_null": sku_not_null,
        "unique_sku_indexes": unique_indexes,
        "sku_not_blank_check": sku_not_blank_check,
        "needs_migration": needs_migration,
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def _new_table_ddl(engine) -> str:
    from models import Product

    ddl = str(CreateTable(Product.__table__).compile(engine))
    return ddl.replace("CREATE TABLE products ", f"CREATE TABLE {NEW_TABLE} ", 1)


def _new_index_statements(engine) -> list[str]:
    from models import Product

    return [str(CreateIndex(index).compile(engine)) for index in Product.__table__.indexes]


def _old_table(engine):
    from sqlalchemy import CheckConstraint, MetaData, UniqueConstraint

    from models import Account, Product

    metadata = MetaData()
    # 先把被引用表放进同一份 MetaData，否则克隆 products 的外键无法解析 accounts。
    Account.__table__.to_metadata(metadata)
    old = Product.__table__.to_metadata(metadata, name=TABLE)
    old.c.sku.nullable = True
    old.constraints = {
        constraint for constraint in old.constraints
        if not isinstance(constraint, (UniqueConstraint, CheckConstraint))
    }
    return old


def _old_table_ddl(engine) -> str:
    ddl = str(CreateTable(_old_table(engine)).compile(engine))
    return ddl.replace("CREATE TABLE products ", f"CREATE TABLE {OLD_TABLE} ", 1)


def _old_index_statements(engine) -> list[str]:
    return [str(CreateIndex(index).compile(engine)) for index in _old_table(engine).indexes]


def _plan(engine) -> list[str]:
    from models import Product

    old_columns = [column["name"] for column in inspect(engine).get_columns(TABLE)]
    new_columns = [column.name for column in Product.__table__.columns]
    missing = sorted(set(new_columns) - set(old_columns))
    if missing:
        raise RuntimeError(
            f"products 旧表缺列 {missing}；请先运行 auto_migrate 补列，再做唯一约束迁移"
        )
    column_list = ", ".join(old_columns)
    return [
        _new_table_ddl(engine),
        f"INSERT INTO {NEW_TABLE} ({column_list}) SELECT {column_list} FROM {TABLE}",
        f"DROP TABLE {TABLE}",
        f"ALTER TABLE {NEW_TABLE} RENAME TO {TABLE}",
        *_new_index_statements(engine),
        "PRAGMA foreign_key_check",
    ]


def _rebuild(engine, new_ddl: str, index_statements: list[str], new_table: str) -> None:
    inspector = inspect(engine)
    old_columns = [column["name"] for column in inspector.get_columns(TABLE)]
    column_list = ", ".join(old_columns)
    copy_sql = (
        f"INSERT INTO {new_table} ({column_list}) "
        f"SELECT {column_list} FROM {TABLE}"
    )
    statements = [
        new_ddl,
        copy_sql,
        f"DROP TABLE {TABLE}",
        f"ALTER TABLE {new_table} RENAME TO {TABLE}",
        *index_statements,
    ]

    raw = engine.raw_connection()
    try:
        connection = raw.driver_connection
        previous_isolation = connection.isolation_level
        connection.isolation_level = None
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=OFF")
            cursor.execute("BEGIN IMMEDIATE")
            for statement in statements:
                cursor.execute(statement)
            violations = cursor.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"{KEY} 外键校验失败: {violations[:5]}")
            cursor.execute("COMMIT")
        except Exception:
            try:
                cursor.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
            connection.isolation_level = previous_isolation
    finally:
        raw.close()


def apply(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "products 表不存在"}
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])
    if not before["needs_migration"]:
        return {"result": "already_applied", "before": before}

    plan = _plan(engine)
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    _rebuild(engine, _new_table_ddl(engine), _new_index_statements(engine), NEW_TABLE)
    after = check(engine)
    if after["blocked"] or after["needs_migration"]:
        raise RuntimeError(f"{KEY} 应用后校验未通过: {after}")
    return {"result": "applied", "before": before, "plan": plan, "after": after}


def rollback(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "products 表不存在"}
    if (not before["sku_not_null"] and not before["unique_sku_indexes"]
            and not before["sku_not_blank_check"]):
        return {"result": "already_rolled_back", "before": before}

    old_columns = [column["name"] for column in inspect(engine).get_columns(TABLE)]
    column_list = ", ".join(old_columns)
    plan = [
        _old_table_ddl(engine),
        f"INSERT INTO {OLD_TABLE} ({column_list}) SELECT {column_list} FROM {TABLE}",
        f"DROP TABLE {TABLE}",
        f"ALTER TABLE {OLD_TABLE} RENAME TO {TABLE}",
        *_old_index_statements(engine),
        "PRAGMA foreign_key_check",
    ]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    _rebuild(engine, _old_table_ddl(engine), _old_index_statements(engine), OLD_TABLE)
    after = check(engine)
    return {"result": "rolled_back", "before": before, "plan": plan, "after": after}


def run(engine, Base=None) -> dict:
    """启动时幂等应用；有存量冲突会抛 ConstraintConflict 让启动失败并给出明细。"""
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
