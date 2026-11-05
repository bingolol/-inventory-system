"""invoices.tax_rate_l1 从 NOT NULL 重建为可空的迁移测试。"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Column, Integer, MetaData, Table, create_engine, inspect, text

from database import Base
from migrations import invoice_line_tax
from models import Invoice


def _legacy_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    metadata = MetaData()
    accounts = Table("accounts", metadata, Column("id", Integer, primary_key=True))
    legacy = Invoice.__table__.to_metadata(metadata, name="invoices")
    legacy.c.tax_rate_l1.nullable = False
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(accounts.insert().values(id=1))
        conn.execute(legacy.insert().values(
            id=1,
            account_id=1,
            invoice_no="LEG-001",
            direction="in",
            invoice_type="ordinary",
            tax_rate_l1=Decimal("0.13"),
            amount_without_tax_l1=Decimal("100.00"),
            tax_amount_l1=Decimal("13.00"),
            amount_with_tax_l1=Decimal("113.00"),
            counterparty_name="虚构供应商",
            issue_date_l1=datetime(2026, 1, 1),
            certification_status_l3="n_a",
            is_red_invoice=False,
            change_type_l1="normal",
            review_status_l1="not_required",
        ))
        conn.execute(text(
            "CREATE TABLE invoice_items ("
            "id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL, "
            "FOREIGN KEY(invoice_id) REFERENCES invoices (id))"
        ))
        conn.execute(text("INSERT INTO invoice_items (id, invoice_id) VALUES (1, 1)"))
    return engine


def test_rebuild_makes_header_tax_rate_nullable_and_preserves_data(tmp_path):
    engine = _legacy_engine(tmp_path)
    invoice_line_tax.run(engine, Base)

    columns = {column["name"]: column for column in inspect(engine).get_columns("invoices")}
    assert columns["tax_rate_l1"]["nullable"] is True
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT invoice_no, tax_rate_l1, amount_with_tax_l1 FROM invoices WHERE id=1"
        )).one()
        assert row[0] == "LEG-001"
        assert str(row[1]) == "0.13"
        assert str(row[2]) == "113"
        assert conn.execute(text(
            "SELECT invoice_id FROM invoice_items WHERE id=1"
        )).scalar() == 1
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []


def test_rebuild_is_idempotent(tmp_path):
    engine = _legacy_engine(tmp_path)
    invoice_line_tax.run(engine, Base)
    invoice_line_tax.run(engine, Base)

    columns = {column["name"]: column for column in inspect(engine).get_columns("invoices")}
    assert columns["tax_rate_l1"]["nullable"] is True
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM invoices")).scalar() == 1
