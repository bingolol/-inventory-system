"""invoice_items 红字行迁移：去旧商品唯一约束、加原票行关联。"""
import os
import tempfile
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import create_engine, inspect, text

from migrations.invoice_red_backfill import run as run_backfill
from migrations.invoice_red_lines import run


def test_migrates_old_invoice_items_table():
    path = os.path.join(
        tempfile.gettempdir(), f"invoice_red_lines_migration_{uuid.uuid4().hex[:8]}.db")
    if os.path.exists(path):
        os.remove(path)
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE invoices (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY)"))
        conn.execute(text(
            "CREATE TABLE invoice_items ("
            "id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL, "
            "product_id INTEGER NOT NULL, quantity_l1 INTEGER NOT NULL, "
            "unit_price_l1 NUMERIC(12,6) NOT NULL, tax_rate_l1 NUMERIC(12,3) NOT NULL, "
            "total_price_l1 NUMERIC(12,2) NOT NULL, "
            "tax_amount_l1 NUMERIC(12,2), amount_with_tax_l1 NUMERIC(12,2), "
            "CONSTRAINT uix_invoice_item_product UNIQUE (invoice_id, product_id))"
        ))
        conn.execute(text("INSERT INTO invoices (id) VALUES (10)"))
        conn.execute(text("INSERT INTO products (id) VALUES (20)"))
        conn.execute(text(
            "INSERT INTO invoice_items (id, invoice_id, product_id, quantity_l1, "
            "unit_price_l1, tax_rate_l1, total_price_l1, tax_amount_l1, amount_with_tax_l1) "
            "VALUES (1, 10, 20, 2, 50.000000, 0.130, 100.00, 13.00, 113.00)"
        ))

    run(engine, None)

    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("invoice_items")}
    assert "original_invoice_item_id" in columns
    unique_names = {
        item.get("name") for item in inspector.get_unique_constraints("invoice_items")
    }
    assert "uix_invoice_item_product" not in unique_names
    assert "uix_invoice_item_original" in unique_names
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT invoice_id, product_id, quantity_l1, total_price_l1, "
            "original_invoice_item_id FROM invoice_items WHERE id = 1"
        )).one()
    assert tuple(row) == (10, 20, 2, 100, None)
    engine.dispose()
    os.remove(path)


def test_backfill_only_marks_legacy_red_invoices():
    from test_support.db_builder import make_temp_file_db

    engine, session, cleanup = make_temp_file_db("legacy_red_")
    try:
        with session() as db:
            old, draft = _legacy_red_booked_dates(db)
            assert old == datetime(2026, 1, 10).date()
            assert draft is None
    finally:
        cleanup()


def _legacy_red_booked_dates(db):
    from models import Invoice

    account_id = 1
    old = Invoice(
        account_id=account_id, invoice_no=f'OLD-RED-{uuid.uuid4().hex[:6].upper()}',
        direction='out', invoice_type='ordinary',
        amount_without_tax_l1=Decimal('-100.00'),
        tax_amount_l1=Decimal('-13.00'), amount_with_tax_l1=Decimal('-113.00'),
        counterparty_name='历史客户', issue_date_l1=datetime(2026, 1, 10),
        is_red_invoice=True, related_original_invoice_id=999,
        change_type_l1='normal', review_status_l1='not_required',
    certification_status_l3='n_a',
    )
    new_draft = Invoice(
        account_id=account_id, invoice_no=f'NEW-RED-{uuid.uuid4().hex[:6].upper()}',
        direction='out', invoice_type='ordinary',
        amount_without_tax_l1=Decimal('-100.00'),
        tax_amount_l1=Decimal('-13.00'), amount_with_tax_l1=Decimal('-113.00'),
        counterparty_name='新客户', issue_date_l1=datetime(2026, 2, 10),
        is_red_invoice=True, related_original_invoice_id=999,
        change_type_l1='return', review_status_l1='confirmed',
    certification_status_l3='n_a',
    )
    db.add_all([old, new_draft])
    db.commit()

    run_backfill(db.get_bind(), None)
    db.expire_all()
    return db.get(Invoice, old.id).booked_date_l1, db.get(Invoice, new_draft.id).booked_date_l1
