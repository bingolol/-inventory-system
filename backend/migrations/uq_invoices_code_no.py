"""发票代码+号码同账本唯一迁移。

口径：
- 新增 invoice_code 选填列；填了与 invoice_no 组成同账本唯一，不跨账本查重。
- 票号/代码比对前归一化（NFKC、去所有空白、大写）；存量先扫后迁，冲突停下报告。
- 旧表级唯一约束 (account_id, invoice_no) 改为两个部分唯一索引：
  * 无代码：(account_id, invoice_no) WHERE invoice_code IS NULL OR invoice_code=''
  * 有代码：(account_id, invoice_code, invoice_no) WHERE invoice_code IS NOT NULL AND invoice_code<>''
- SQLite 不支持 DROP CONSTRAINT，需重建 invoices 表。

回滚会恢复旧唯一约束 (account_id, invoice_no)；若存量里已有「同号不同代码」数据，
回滚会先停下报告，不删除也不改写业务数据。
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

KEY = "uq_invoices_code_no"
TITLE = "发票代码+号码同账本唯一"
TABLE = "invoices"
NEW_TABLE = "invoices_uq_new"
OLD_TABLE = "invoices_uq_old"

_WHITESPACE = re.compile(r"[\s\u3000]+")
_NEW_INDEXES = ("uix_account_invoice_no_only", "uix_account_invoice_code_no")


def normalize_invoice_key(value) -> str:
    if value is None:
        return ""
    return _WHITESPACE.sub("", unicodedata.normalize("NFKC", str(value))).upper()


def _rows(engine, has_code: bool = True) -> list[dict]:
    code_expr = "invoice_code" if has_code else "'' AS invoice_code"
    with engine.connect() as conn:
        result = conn.execute(text(
            f"SELECT id, account_id, invoice_no, {code_expr} FROM invoices ORDER BY id"
        ))
        return [dict(row._mapping) for row in result]


def _index_names(engine) -> set[str]:
    return {item.get("name") for item in inspect(engine).get_indexes(TABLE)}


def check(engine) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(TABLE):
        return {"table_exists": False, "blocked": False, "needs_migration": False,
                "blockers": [], "detail": "invoices 表不存在"}

    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    has_code = "invoice_code" in columns
    index_names = _index_names(engine)
    has_new_indexes = all(name in index_names for name in _NEW_INDEXES)
    # 旧约束可能是表级约束（sqlite_autoindex），也可能被迁移成同名索引
    has_old_unique = "uix_account_invoice_no" in index_names
    rows = _rows(engine, has_code)

    blank = [{"id": row["id"], "account_id": row["account_id"]}
             for row in rows if not (row["invoice_no"] or "").strip()]

    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        no = normalize_invoice_key(row["invoice_no"])
        if not no:
            continue
        code = normalize_invoice_key(row.get("invoice_code"))
        key = (row["account_id"], code or "NOCODE", no)
        groups.setdefault(key, []).append(row)
    duplicates = []
    for (account_id, code, no), members in groups.items():
        if len(members) > 1:
            duplicates.append({
                "account_id": account_id,
                "invoice_code": "" if code == "NOCODE" else code,
                "invoice_no": no,
                "invoice_ids": [member["id"] for member in members],
            })

    non_normalized = []
    for row in rows:
        no = row["invoice_no"] or ""
        code = row.get("invoice_code") or ""
        if no and no != normalize_invoice_key(no):
            non_normalized.append({"id": row["id"], "field": "invoice_no",
                                   "raw": no, "normalized": normalize_invoice_key(no)})
        if code and code != normalize_invoice_key(code):
            non_normalized.append({"id": row["id"], "field": "invoice_code",
                                   "raw": code, "normalized": normalize_invoice_key(code)})

    blockers = []
    if blank:
        blockers.append({"type": "blank_invoice_no", "rows": blank[:20], "total": len(blank)})
    if duplicates:
        blockers.append({"type": "duplicate_invoice", "groups": duplicates[:20],
                         "total": len(duplicates)})
    if non_normalized:
        blockers.append({"type": "non_normalized_invoice_key", "rows": non_normalized[:20],
                         "total": len(non_normalized)})

    needs_migration = (not has_code) or (not has_new_indexes) or has_old_unique
    return {
        "table_exists": True,
        "total_rows": len(rows),
        "has_invoice_code": has_code,
        "has_new_partial_indexes": has_new_indexes,
        "has_old_unique_invoice_no": has_old_unique,
        "needs_migration": needs_migration,
        "blocked": bool(blockers),
        "blockers": blockers,
    }


def _new_table_ddl(engine) -> str:
    from models import Invoice

    ddl = str(CreateTable(Invoice.__table__).compile(engine))
    return ddl.replace("CREATE TABLE invoices ", f"CREATE TABLE {NEW_TABLE} ", 1)


def _new_index_statements(engine) -> list[str]:
    from models import Invoice

    return [str(CreateIndex(index).compile(engine)) for index in Invoice.__table__.indexes]


def _old_table(engine):
    from sqlalchemy import MetaData

    from models import Account, Invoice

    metadata = MetaData()
    Account.__table__.to_metadata(metadata)
    old = Invoice.__table__.to_metadata(metadata, name=TABLE)
    old._columns.remove(old.c.invoice_code)
    old.indexes = {index for index in old.indexes if index.name not in _NEW_INDEXES}
    return old


def _old_table_ddl(engine) -> str:
    ddl = str(CreateTable(_old_table(engine)).compile(engine))
    return ddl.replace("CREATE TABLE invoices ", f"CREATE TABLE {OLD_TABLE} ", 1)


def _old_index_statements(engine) -> list[str]:
    # 旧约束在 SQLite 里是表级 UNIQUE，回滚用等价唯一索引恢复，避免重建 DDL 里
    # 动态追加表级约束带来的绑定问题。
    statements = ["CREATE UNIQUE INDEX uix_account_invoice_no "
                  "ON invoices (account_id, invoice_no)"]
    statements.extend(str(CreateIndex(index).compile(engine))
                      for index in _old_table(engine).indexes)
    return statements


def _copy_expressions(engine) -> tuple[list[str], list[str]]:
    from models import Invoice

    old_columns = [column["name"] for column in inspect(engine).get_columns(TABLE)]
    new_columns = [column.name for column in Invoice.__table__.columns]
    missing = sorted(set(new_columns) - set(old_columns))
    # auto_migrate 可能已经先把 invoice_code 列补上；此时 missing 为空。
    if missing not in ([], ["invoice_code"]):
        raise RuntimeError(
            f"invoices 旧表与新模型列差异异常: missing={missing}；请先运行 auto_migrate"
        )
    select = ["''" if column == "invoice_code" and column in missing else column
              for column in new_columns]
    return new_columns, select


def _plan(engine) -> list[str]:
    new_columns, select = _copy_expressions(engine)
    return [
        _new_table_ddl(engine),
        f"INSERT INTO {NEW_TABLE} ({', '.join(new_columns)}) "
        f"SELECT {', '.join(select)} FROM {TABLE}",
        f"DROP TABLE {TABLE}",
        f"ALTER TABLE {NEW_TABLE} RENAME TO {TABLE}",
        *_new_index_statements(engine),
        "PRAGMA foreign_key_check",
    ]


def _rebuild(engine, new_ddl: str, insert_sql: str, index_statements: list[str],
             new_table: str, old_table: str) -> None:
    statements = [
        new_ddl,
        insert_sql,
        f"DROP TABLE {old_table}",
        f"ALTER TABLE {new_table} RENAME TO {old_table}",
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


def _rollback_conflicts(engine) -> list[dict]:
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT account_id, invoice_no, COUNT(*) AS cnt, "
            "GROUP_CONCAT(id) AS ids FROM invoices GROUP BY account_id, invoice_no "
            "HAVING COUNT(*) > 1"
        ))
        return [
            {"account_id": row.account_id, "invoice_no": row.invoice_no,
             "count": row.cnt, "invoice_ids": row.ids}
            for row in result
        ]


def apply(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "invoices 表不存在"}
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])
    if not before["needs_migration"]:
        return {"result": "already_applied", "before": before}

    new_columns, select = _copy_expressions(engine)
    insert_sql = (f"INSERT INTO {NEW_TABLE} ({', '.join(new_columns)}) "
                  f"SELECT {', '.join(select)} FROM {TABLE}")
    plan = _plan(engine)
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    _rebuild(engine, _new_table_ddl(engine), insert_sql,
             _new_index_statements(engine), NEW_TABLE, TABLE)
    after = check(engine)
    if after["blocked"] or after["needs_migration"]:
        raise RuntimeError(f"{KEY} 应用后校验未通过: {after}")
    return {"result": "applied", "before": before, "plan": plan, "after": after}


def rollback(engine, dry_run: bool) -> dict:
    before = check(engine)
    if not before["table_exists"]:
        return {"result": "skipped", "reason": "invoices 表不存在"}
    if before["has_invoice_code"] is False and before["has_old_unique_invoice_no"]:
        return {"result": "already_rolled_back", "before": before}

    conflicts = _rollback_conflicts(engine)
    if conflicts:
        raise ConstraintConflict(KEY, [{
            "type": "rollback_would_conflict_old_unique",
            "message": "回滚会恢复 (account_id, invoice_no) 唯一约束；存在同号不同代码的数据",
            "groups": conflicts[:20],
            "total": len(conflicts),
        }])

    old_columns = [column.name for column in _old_table(engine).columns]
    select = [column if column != "invoice_code" else None for column in old_columns]
    old_columns = [column for column, expr in zip(old_columns, select) if expr is not None]
    insert_sql = (f"INSERT INTO {OLD_TABLE} ({', '.join(old_columns)}) "
                  f"SELECT {', '.join(old_columns)} FROM {TABLE}")
    plan = [
        _old_table_ddl(engine),
        insert_sql,
        f"DROP TABLE {TABLE}",
        f"ALTER TABLE {OLD_TABLE} RENAME TO {TABLE}",
        *_old_index_statements(engine),
        "PRAGMA foreign_key_check",
    ]
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    _rebuild(engine, _old_table_ddl(engine), insert_sql,
             _old_index_statements(engine), OLD_TABLE, TABLE)
    return {"result": "rolled_back", "before": before, "plan": plan,
            "after": check(engine)}


def run(engine, Base=None) -> dict:
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
