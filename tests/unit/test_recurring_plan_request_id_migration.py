"""周期费用计划幂等键迁移：旧库补列、部分唯一索引、存量重复阻断、回滚不删数据。

用单元测试共享内存库重建最小旧表，不另建引擎也不碰真实 inventory.db（AP-10）。
"""
import pytest
from sqlalchemy import inspect, text

from migrations.uq_recurring_plan_request_id import (
    INDEX_NAME, REQUIRED_COLUMNS, apply, check, rollback,
)
from migrations.unique_constraints_common import ConstraintConflict

TABLE = "recurring_expense_plans"
# 旧库形状：表已存在，但没有请求号/写入人/指纹三列
_OLD_TABLE = (
    "CREATE TABLE recurring_expense_plans ("
    "id INTEGER PRIMARY KEY, account_id INTEGER, category TEXT)",
)
_FULL_TABLE = (
    "CREATE TABLE recurring_expense_plans ("
    "id INTEGER PRIMARY KEY, account_id INTEGER, category TEXT, "
    "request_id TEXT, created_by TEXT, payload_fingerprint TEXT)",
)


def _reset(db, ddl, rows=()):
    engine = db.get_bind()
    with engine.begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
        for statement in ddl:
            conn.execute(text(statement))
        for row in rows:
            conn.execute(text(
                f"INSERT INTO {TABLE} (id, account_id, category, request_id) "
                "VALUES (:id, :account_id, :category, :request_id)"), row)
    return engine


def _columns(engine):
    return {column["name"] for column in inspect(engine).get_columns(TABLE)}


def _indexes(engine):
    return {item["name"] for item in inspect(engine).get_indexes(TABLE)}


def test_old_table_gets_columns_and_partial_unique_index(db):
    engine = _reset(db, _OLD_TABLE)
    before = check(engine)
    assert before["has_column"] is False
    assert before["needs_migration"] is True

    preview = apply(engine, dry_run=True)
    assert preview["result"] == "dry_run"
    assert len(preview["plan"]) == 1 + len(REQUIRED_COLUMNS), "三列 + 一条唯一索引"
    assert "WHERE request_id IS NOT NULL" in preview["plan"][-1]
    assert _columns(engine).isdisjoint(REQUIRED_COLUMNS), "dry-run 不得写库"

    applied = apply(engine, dry_run=False)
    assert applied["result"] == "applied"
    assert set(REQUIRED_COLUMNS) <= _columns(engine)
    assert INDEX_NAME in _indexes(engine)
    assert check(engine)["needs_migration"] is False, "重复应用应幂等"


def test_duplicate_request_id_blocks_migration(db):
    engine = _reset(db, _FULL_TABLE, rows=[
        {"id": 1, "account_id": 1, "category": "水电", "request_id": "R-1"},
        {"id": 2, "account_id": 1, "category": "水电", "request_id": "R-1"},
    ])
    state = check(engine)
    assert state["blocked"] is True
    assert state["blockers"][0]["type"] == "duplicate_request_id"
    assert state["blockers"][0]["groups"][0]["ids"] == [1, 2]

    with pytest.raises(ConstraintConflict):
        apply(engine, dry_run=False)
    assert INDEX_NAME not in _indexes(engine), "冲突时不得留下索引"


def test_same_request_id_in_different_accounts_is_not_a_conflict(db):
    engine = _reset(db, _FULL_TABLE, rows=[
        {"id": 1, "account_id": 1, "category": "水电", "request_id": "R-1"},
        {"id": 2, "account_id": 2, "category": "水电", "request_id": "R-1"},
    ])
    assert check(engine)["blocked"] is False, "唯一性按账本隔离"
    assert apply(engine, dry_run=False)["result"] == "applied"


def test_rollback_only_drops_index(db):
    engine = _reset(db, _OLD_TABLE)
    apply(engine, dry_run=False)
    with engine.begin() as conn:
        conn.execute(text(
            f"INSERT INTO {TABLE} (id, account_id, category, request_id) "
            "VALUES (1, 1, '房租', 'R-1')"))
    assert rollback(engine, dry_run=False)["result"] == "rolled_back"

    assert set(REQUIRED_COLUMNS) <= _columns(engine), "回滚保留列，不丢数据"
    assert INDEX_NAME not in _indexes(engine)
    with engine.connect() as conn:
        assert conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar() == 1
