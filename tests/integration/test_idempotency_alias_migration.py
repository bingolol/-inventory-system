"""幂等键别名迁移：别名列 client_request_id_l1 回填到 idempotency_key 的统一前缀。"""
import os
import tempfile
import uuid

from sqlalchemy import create_engine, text

from migrations.idempotency_alias import run


def _make_engine():
    path = os.path.join(
        tempfile.gettempdir(), f"idempotency_alias_{uuid.uuid4().hex[:8]}.db")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE payments ("
            "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, "
            "client_request_id_l1 VARCHAR(100), idempotency_key VARCHAR(120))"
        ))
    return engine


def test_backfills_legacy_column_into_unified_key():
    engine = _make_engine()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO payments (id, account_id, client_request_id_l1, idempotency_key) "
            "VALUES (1, 1, 'legacy-001', NULL)"
        ))
        conn.execute(text(
            "INSERT INTO payments (id, account_id, client_request_id_l1, idempotency_key) "
            "VALUES (2, 1, NULL, 'key:explicit-001')"
        ))
        conn.execute(text(
            "INSERT INTO payments (id, account_id, client_request_id_l1, idempotency_key) "
            "VALUES (3, 2, '  legacy-002  ', NULL)"
        ))

    run(engine, None)
    run(engine, None)

    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, idempotency_key FROM payments ORDER BY id"
        )).all()
    assert rows == [
        (1, "client:legacy-001"),
        (2, "key:explicit-001"),
        (3, "client:legacy-002"),
    ]


def test_skips_legacy_row_when_unified_key_already_exists():
    engine = _make_engine()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO payments (id, account_id, client_request_id_l1, idempotency_key) "
            "VALUES (1, 1, 'legacy-001', 'client:legacy-001')"
        ))
        conn.execute(text(
            "INSERT INTO payments (id, account_id, client_request_id_l1, idempotency_key) "
            "VALUES (2, 1, 'legacy-001', NULL)"
        ))

    run(engine, None)

    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, idempotency_key FROM payments ORDER BY id"
        )).all()
    assert rows == [(1, "client:legacy-001"), (2, None)]
