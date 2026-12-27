"""蓝票同票同商品唯一（部分唯一索引）与红票多行分别冲不同蓝票行放行。"""

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from factories import ensure_test_product
from helpers import get_account_id, make_headers
from models import Invoice, InvoiceItem


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _invoice(db, *, is_red=False, original=None):
    invoice = Invoice(
        account_id=get_account_id(),
        invoice_no=f"BLUE-UQ-{uuid.uuid4().hex[:10].upper()}",
        direction="out" if is_red else "in",
        invoice_type="ordinary",
        amount_without_tax_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("13.00"),
        amount_with_tax_l1=Decimal("113.00"),
        counterparty_name="蓝票唯一性测试",
        issue_date_l1=datetime(2026, 6, 15),
        is_red_invoice=is_red,
        certification_status_l3="n_a",
        change_type_l1="normal",
        review_status_l1="pending" if is_red else "not_required",
        related_original_invoice_id=original,
    )
    db.add(invoice)
    db.flush()
    return invoice


def _item(db, invoice, product_id, *, original_invoice_item_id=None):
    item = InvoiceItem(
        invoice_id=invoice.id,
        product_id=product_id,
        quantity_l1=1,
        unit_price_l1=Decimal("100.00"),
        tax_rate_l1=Decimal("0.13"),
        total_price_l1=Decimal("100.00"),
        tax_amount_l1=Decimal("13.00"),
        amount_with_tax_l1=Decimal("113.00"),
        original_invoice_item_id=original_invoice_item_id,
    )
    db.add(item)
    db.flush()
    return item


def test_blue_duplicate_product_rejected_by_api(client):
    """应用层先拦：同一蓝票同商品多行 422 ORDER_DUPLICATE_PRODUCT。"""
    product_id = ensure_test_product()
    payload = {
        "invoice_no": f"BLUE-API-{uuid.uuid4().hex[:10].upper()}",
        "invoice_code": "",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "226.00",
        "tax_rate": "0.13",
        "tax_amount": "26.00",
        "counterparty_name": "蓝票唯一性供应商",
        "seller_name": "蓝票唯一性供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"},
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"},
        ],
    }
    response = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "ORDER_DUPLICATE_PRODUCT"


def test_invoice_number_duplicate_wins_over_duplicate_product(client, db):
    """同一请求同时违反票号唯一与同商品重复：按顺位先报 409 INVOICE_DUPLICATE_NUMBER。"""
    product_id = ensure_test_product()
    existing = _invoice(db)
    db.commit()

    payload = {
        "invoice_no": existing.invoice_no,
        "invoice_code": "",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "226.00",
        "tax_rate": "0.13",
        "tax_amount": "26.00",
        "counterparty_name": "蓝票唯一性供应商",
        "seller_name": "蓝票唯一性供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"},
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"},
        ],
    }
    response = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"


def test_blue_duplicate_product_rejected_by_partial_unique_index(db):
    """DB 层兜底：绕过应用层直插同票同商品蓝票行，部分唯一索引拒绝。"""
    product_id = ensure_test_product()
    invoice = _invoice(db)
    _item(db, invoice, product_id)

    with pytest.raises(IntegrityError) as exc:
        _item(db, invoice, product_id)
    # SQLite 部分唯一索引报错不带索引名，按冲突列定位到本索引
    assert "UNIQUE constraint failed" in str(exc.value)
    assert "invoice_items.invoice_id, invoice_items.product_id" in str(exc.value)
    db.rollback()


def test_red_lines_same_product_against_distinct_originals_allowed(db):
    """红票多行同商品、分别冲不同蓝票行：带原票行 ID，不受部分唯一索引限制。"""
    product_id = ensure_test_product()
    blue_a = _invoice(db)
    blue_b = _invoice(db)
    original_a = _item(db, blue_a, product_id)
    original_b = _item(db, blue_b, product_id)

    red = _invoice(db, is_red=True, original=blue_a.id)
    red_a = _item(db, red, product_id, original_invoice_item_id=original_a.id)
    red_b = _item(db, red, product_id, original_invoice_item_id=original_b.id)
    db.commit()

    assert red_a.original_invoice_item_id != red_b.original_invoice_item_id
    assert db.query(InvoiceItem).filter(
        InvoiceItem.invoice_id == red.id, InvoiceItem.product_id == product_id
    ).count() == 2
