"""单据号持久序列 + 单号唯一索引迁移。

口径：
- 采购/销售/垫付单号改用 document_sequences 原子取号，禁止 COUNT(*)+1 / max+1。
- 单号在账本内唯一；空单号不参与唯一索引。
- 迁移先扫描存量单号：同账本重复就停下报告，不自动改号。
- 无法解析的存量单号同样阻断迁移：解析不出序号就无法正确播种持久序列，
  猜一个值继续会让后续取号撞号或跳号；必须人工核对单号后重跑。
- 序号段允许任意位数：sequencer 用 {seq:02d} 生成两位、超过 99 后自然三位；
  更早版本可能留下单位数（...-1），收窄到两位会把这类历史单号误判为无法解析。
- 回滚删除序列与唯一索引；不回改已生成单号。
"""
from __future__ import annotations

import re

from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateTable

from migrations.unique_constraints_common import (
    ConstraintConflict,
    ConstraintSpec,
    register,
)

KEY = "uq_document_sequences"
TITLE = "单据号持久序列与单号唯一"
TABLE = "document_sequences"

_ORDER_RE = re.compile(
    r"^(CG|RG|XS)(\d{4})[—-](\d{1,2})-(\d{1,2})-(\d{1,2}):(\d{1,2})-(\d{1,})$"
)
_ADVANCE_RE = re.compile(r"^PA-(\d{4})-(\d+)$")
_UNIQUE_INDEXES = (
    ("purchase_orders", "uix_account_purchase_order_no", "order_no"),
    ("sale_orders", "uix_account_sale_order_no", "order_no"),
    ("personal_advances", "uix_account_personal_advance_no", "advance_no"),
)


def _index_names(engine, table: str) -> set[str]:
    return {item.get("name") for item in inspect(engine).get_indexes(table)}


def _scan_orders(engine, table: str, column: str, label: str) -> dict:
    inspector = inspect(engine)
    if not inspector.has_table(table):
        return {"table": table, "label": label, "rows": [], "failures": [], "duplicates": []}
    with engine.connect() as conn:
        rows = [dict(row._mapping) for row in conn.execute(text(
            f"SELECT id, account_id, {column} AS doc_no FROM {table} ORDER BY id"
        ))]
    failures = []
    duplicates = []
    groups: dict[tuple, list[int]] = {}
    for row in rows:
        doc_no = (row["doc_no"] or "").strip()
        if not doc_no:
            continue
        groups.setdefault((row["account_id"], doc_no), []).append(row["id"])
        if table == "personal_advances":
            if not _ADVANCE_RE.match(doc_no):
                failures.append({"table": table, "id": row["id"], "doc_no": doc_no})
        elif not _ORDER_RE.match(doc_no):
            failures.append({"table": table, "id": row["id"], "doc_no": doc_no})
    for (account_id, doc_no), ids in groups.items():
        if len(ids) > 1:
            duplicates.append({"table": table, "account_id": account_id,
                               "doc_no": doc_no, "ids": ids})
    return {"table": table, "label": label, "rows": rows,
            "failures": failures, "duplicates": duplicates}


def _seed_values(scans: list[dict]) -> list[dict]:
    """把存量单号解析成 (account_id, doc_type, period_key, last_number) 最大值。"""
    seeds: dict[tuple, int] = {}
    for scan in scans:
        table = scan["table"]
        for row in scan["rows"]:
            doc_no = (row["doc_no"] or "").strip()
            if not doc_no:
                continue
            if table == "personal_advances":
                match = _ADVANCE_RE.match(doc_no)
                if not match:
                    raise RuntimeError(
                        f"无法解析{scan['label']}单号，迁移停止: id={row['id']} doc_no={doc_no!r}")
                account_id = row["account_id"]
                key = (account_id, "PA", match.group(1))
                number = int(match.group(2))
            else:
                match = _ORDER_RE.match(doc_no)
                if not match:
                    raise RuntimeError(
                        f"无法解析{scan['label']}单号，迁移停止: id={row['id']} doc_no={doc_no!r}")
                account_id = row["account_id"]
                prefix, year, month, day = (match.group(1), int(match.group(2)),
                                            int(match.group(3)), int(match.group(4)))
                key = (account_id, prefix, f"{year}-{month:02d}-{day:02d}")
                number = int(match.group(7))
            seeds[key] = max(seeds.get(key, 0), number)
    return [
        {"account_id": account_id, "doc_type": doc_type,
         "period_key": period_key, "last_number": last_number}
        for (account_id, doc_type, period_key), last_number in seeds.items()
    ]


def check(engine) -> dict:
    has_table = inspect(engine).has_table(TABLE)
    scans = [
        _scan_orders(engine, "purchase_orders", "order_no", "采购单"),
        _scan_orders(engine, "sale_orders", "order_no", "销售单"),
        _scan_orders(engine, "personal_advances", "advance_no", "垫付单"),
    ]
    failures = [failure for scan in scans for failure in scan["failures"]]
    duplicates = [duplicate for scan in scans for duplicate in scan["duplicates"]]
    missing_indexes = [
        {"table": table, "index": index_name}
        for table, index_name, _column in _UNIQUE_INDEXES
        if inspect(engine).has_table(table) and index_name not in _index_names(engine, table)
    ]
    sequence_rows = 0
    if has_table:
        with engine.connect() as conn:
            sequence_rows = conn.execute(text(
                "SELECT COUNT(*) FROM document_sequences"
            )).scalar() or 0

    blockers = []
    if duplicates:
        blockers.append({"type": "duplicate_doc_no", "groups": duplicates[:20],
                         "total": len(duplicates)})
    if failures:
        # 不能猜序号继续：解析失败与重复单号同级阻断，人工核对后重跑。
        blockers.append({"type": "unparsable_doc_no", "rows": failures[:20],
                         "total": len(failures)})
    return {
        "table_exists": has_table,
        "sequence_rows": sequence_rows,
        "missing_unique_indexes": missing_indexes,
        "needs_migration": (not has_table) or bool(missing_indexes),
        "blocked": bool(blockers),
        "blockers": blockers,
        "seeds_preview": [] if failures else _seed_values(scans)[:20],
    }


def _plan(engine) -> list[str]:
    from models import DocumentSequence

    statements = []
    if not inspect(engine).has_table(TABLE):
        statements.append(str(CreateTable(DocumentSequence.__table__).compile(engine)))
    statements.append("-- seed document_sequences from parsed existing doc numbers")
    statements.extend(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {table} (account_id, {column}) "
        f"WHERE {column} IS NOT NULL AND {column} <> ''"
        for table, index_name, column in _UNIQUE_INDEXES
        if inspect(engine).has_table(table)
    )
    return statements


def apply(engine, dry_run: bool) -> dict:
    # 启动时每次都会调用 run()：已完成迁移就立即返回，避免全表扫描拖慢启动。
    index_status = [
        (table, index_name, inspect(engine).has_table(table)
         and index_name in _index_names(engine, table))
        for table, index_name, _column in _UNIQUE_INDEXES
    ]
    if inspect(engine).has_table(TABLE) and all(done for _t, _i, done in index_status):
        return {"result": "already_applied"}

    before = check(engine)
    if before["blocked"]:
        raise ConstraintConflict(KEY, before["blockers"])

    plan = _plan(engine)
    if dry_run:
        return {"result": "dry_run", "before": before, "plan": plan}

    from models import DocumentSequence

    if not inspect(engine).has_table(TABLE):
        with engine.begin() as conn:
            conn.execute(text(str(CreateTable(DocumentSequence.__table__).compile(engine))))

    scans = [
        _scan_orders(engine, "purchase_orders", "order_no", "采购单"),
        _scan_orders(engine, "sale_orders", "order_no", "销售单"),
        _scan_orders(engine, "personal_advances", "advance_no", "垫付单"),
    ]
    seeds = _seed_values(scans)
    with engine.begin() as conn:
        for seed in seeds:
            conn.execute(text(
                """
                INSERT INTO document_sequences
                    (account_id, doc_type, period_key, last_number, updated_at)
                VALUES (:account_id, :doc_type, :period_key, :last_number, CURRENT_TIMESTAMP)
                ON CONFLICT(account_id, doc_type, period_key)
                DO UPDATE SET last_number = MAX(document_sequences.last_number,
                                                excluded.last_number),
                              updated_at = CURRENT_TIMESTAMP
                """
            ), seed)
        for table, index_name, column in _UNIQUE_INDEXES:
            if inspect(engine).has_table(table):
                conn.execute(text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
                    f"ON {table} (account_id, {column}) "
                    f"WHERE {column} IS NOT NULL AND {column} <> ''"
                ))

    after = check(engine)
    if after["blocked"] or after["needs_migration"]:
        raise RuntimeError(f"{KEY} 应用后校验未通过: {after}")
    return {"result": "applied", "before": before, "plan": plan,
            "seeded_rows": len(seeds), "after": after}


def rollback(engine, dry_run: bool) -> dict:
    statements = []
    for table, index_name, _column in _UNIQUE_INDEXES:
        if inspect(engine).has_table(table) and index_name in _index_names(engine, table):
            statements.append(f"DROP INDEX IF EXISTS {index_name}")
    if inspect(engine).has_table(TABLE):
        statements.append(f"DROP TABLE IF EXISTS {TABLE}")
    if not statements:
        return {"result": "already_rolled_back", "before": check(engine)}
    if dry_run:
        return {"result": "dry_run", "before": check(engine), "plan": statements}

    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))
    return {"result": "rolled_back", "plan": statements, "after": check(engine)}


def run(engine, Base=None) -> dict:
    return apply(engine, dry_run=False)


register(ConstraintSpec(key=KEY, title=TITLE, table=TABLE,
                        check=check, apply=apply, rollback=rollback))
