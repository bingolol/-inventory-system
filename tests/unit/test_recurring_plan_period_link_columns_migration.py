"""周期费用属期表关联五列（#341）：旧库经启动 auto_migrate 补列、存量行不丢。

用单元测试共享内存库重建旧表形状，不另建引擎也不碰真实 inventory.db（AP-10）。
五列全部可空，无需 LEGACY_BACKFILL 登记；CheckConstraint 只随 create_all
落在新建库上，旧库不追溯重建表（规格 §一）。
"""
import pytest
from sqlalchemy import inspect, text

from migrations.auto_migrate import run as auto_migrate

TABLE = "recurring_expense_plan_periods"
LINK_COLUMNS = {"amount_l1", "request_id", "payload_fingerprint",
                "cancelled_by", "cancelled_at"}
# 旧库形状：表已存在，但没有关联五列
_OLD_TABLE = (
    "CREATE TABLE recurring_expense_plan_periods ("
    "id INTEGER PRIMARY KEY, "
    "account_id INTEGER NOT NULL, "
    "plan_id INTEGER NOT NULL, "
    "period VARCHAR(7) NOT NULL, "
    "state VARCHAR(20) NOT NULL, "
    "expense_id INTEGER, "
    "decided_by VARCHAR(100), "
    "decided_at DATETIME, "
    "notes TEXT, "
    "CONSTRAINT ck_recurring_plan_period_state CHECK "
    "(state IN ('not_applicable','missing','expense_linked')), "
    "CONSTRAINT uix_recurring_plan_period UNIQUE (plan_id, period))"
)


def _reset(db):
    engine = db.get_bind()
    with engine.begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
        conn.execute(text(_OLD_TABLE))
        conn.execute(text(
            f"INSERT INTO {TABLE} (id, account_id, plan_id, period, state, notes) "
            "VALUES (1, 1, 1, '2026-06', 'not_applicable', '本月免租')"))
    return engine


def _columns(engine):
    return {column["name"] for column in inspect(engine).get_columns(TABLE)}


def test_old_table_gets_five_columns_and_keeps_rows(db):
    engine = _reset(db)
    assert LINK_COLUMNS.isdisjoint(_columns(engine)), "用例前提：旧表没有关联五列"

    auto_migrate(engine, _base_metadata())

    assert LINK_COLUMNS <= _columns(engine), "五列全部补齐"
    with engine.connect() as conn:
        row = conn.execute(text(
            f"SELECT id, period, state, amount_l1, request_id, cancelled_at "
            f"FROM {TABLE} WHERE id = 1")).one()
    assert row[0] == 1 and row[1] == "2026-06" and row[2] == "not_applicable"
    assert row[3] is None and row[4] is None and row[5] is None, \
        "存量行新列如实为空，不回填猜值"


def test_reapply_is_noop(db):
    engine = _reset(db)
    auto_migrate(engine, _base_metadata())
    auto_migrate(engine, _base_metadata())
    assert LINK_COLUMNS <= _columns(engine)
    with engine.connect() as conn:
        count = conn.execute(text(f"SELECT COUNT(*) FROM {TABLE}")).scalar()
    assert count == 1, "重复应用不重复补列也不动存量行"


def _base_metadata():
    import database
    return database.Base
