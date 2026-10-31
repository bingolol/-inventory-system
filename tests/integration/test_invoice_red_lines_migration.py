"""invoice_items 红字行迁移：去旧商品唯一约束、加原票行关联。"""
import os
import tempfile
import uuid

from sqlalchemy import create_engine, inspect, text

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
