"""单据号迁移：解析失败必须阻断，序号段吃满三位以上。"""

import pytest
from sqlalchemy import create_engine, text

from migrations.uq_document_sequences import _ORDER_RE, _seed_values, apply, check
from migrations.unique_constraints_common import ConstraintConflict


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'seq.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE purchase_orders (id INTEGER PRIMARY KEY, account_id INTEGER, order_no TEXT)"))
        conn.execute(text(
            "CREATE TABLE sale_orders (id INTEGER PRIMARY KEY, account_id INTEGER, order_no TEXT)"))
        conn.execute(text(
            "CREATE TABLE personal_advances (id INTEGER PRIMARY KEY, account_id INTEGER, advance_no TEXT)"))
    return engine


def test_order_regex_accepts_any_sequence_width():
    """两位是现行格式，三位是 99 之后的自然扩展，单位数是更早版本的历史遗留。"""
    assert _ORDER_RE.match("CG2026—02-17-20:01-1")
    assert _ORDER_RE.match("CG2026—02-17-20:01-01")
    assert _ORDER_RE.match("CG2026—02-17-20:01-100")
    assert _ORDER_RE.match("XS2026—02-17-20:01-1000")


def test_seed_values_reads_three_digit_sequence():
    scans = [{
        "table": "purchase_orders", "label": "采购单",
        "rows": [{"id": 1, "account_id": 1, "doc_no": "CG2026—02-17-20:01-100"}],
        "failures": [], "duplicates": [],
    }]
    assert _seed_values(scans) == [{
        "account_id": 1, "doc_type": "CG",
        "period_key": "2026-02-17", "last_number": 100,
    }]


def test_unparsable_doc_no_blocks_instead_of_guessing(tmp_path):
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO purchase_orders (id, account_id, order_no) VALUES (1, 1, 'PO-001')"))

    result = check(engine)
    assert result["blocked"] is True
    assert result["blockers"][0]["type"] == "unparsable_doc_no"
    assert result["seeds_preview"] == []

    with pytest.raises(ConstraintConflict):
        apply(engine, dry_run=False)
