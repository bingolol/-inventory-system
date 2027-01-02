"""Real HTTP: a red invoice cannot attach a different business order.

Both orders are actually created through public commands in isolated synthetic
ledgers. A historical corrupted link is loaded only through the independent
read/write test-copy fixture, never by relaxing any production trigger.
"""
from decimal import Decimal
import uuid

import pytest

from factories import api_create_customer, api_create_product
from helpers import get_account_id
from models import Invoice, SaleOrder
from models_finance import AccountMove
from tests.integration.test_no_invoice_sale import _post_no_invoice_sale
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_red_invoice_lines import (
    _business_rows, _purchase_invoice, _red_items, _reverse, _sale_invoice,
)

pytestmark = pytest.mark.integration


def _unrelated_sale(client, db):
    customer, _ = api_create_customer(client, _headers(), name="合成独立客户B")
    product, _ = api_create_product(client, _headers(), name="合成独立服务B", track_inventory=False)
    result = _post_no_invoice_sale(client, customer_id=customer, tax_rate="0.13", items=[
        {"product_id": product, "quantity": 1, "gross_unit_price": "226.00"}])
    assert result.status_code == 200, result.text
    identity = result.json()["data"]["sale_id"]
    row = db.query(SaleOrder).filter_by(account_id=get_account_id(), id=identity).one()
    assert row.total_price_l1 == Decimal("226") and row.tax_amount_l1 == Decimal("26")
    assert _sale_detail(client, identity)["has_invoice"] is False
    return identity


def _sale_detail(client, identity):
    result = client.get(f"/api/sales/{identity}", headers=_headers())
    assert result.status_code == 200, result.text
    return result.json()


def _red_payload(original, *, pending=False, **link):
    items = _red_items(original, [(0, 1, "-100.00", "-13.00", "-113.00")])
    payload = {
        "invoice_no": f"RED-ORDER-LINK-{uuid.uuid4().hex.upper()}",
        "direction": original.direction, "invoice_type": original.invoice_type, "is_red_invoice": True,
        "related_original_invoice_id": original.id, "amount_with_tax": "-113.00", "tax_amount": "-13.00",
        "tax_rate": "0.13", "issue_date": "2026-06-20", "change_type": "return", "change_date": "2026-06-20",
        "certification_status": "n_a", "counterparty_name": original.counterparty_name,
        "seller_name": original.seller_name, "buyer_name": original.buyer_name, "items": items,
        **link,
    }
    if pending:
        payload.update(review_status="pending", review_reason="合成原行仍需核实")
    return payload


def _post_red(client, payload):
    return client.post("/api/invoices/quick", headers=_headers(), json=payload)


def _assert_rejected(response):
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR", response.text
    assert "原蓝票" in response.json()["error"]["message"], response.text


def test_red_create_rejects_unrelated_sale_with_zero_business_write_and_correct_link_can_reverse(client, db):
    _switch_to_general(client)
    original, _ = _sale_invoice(client, db)
    original_id, own_order = original.id, original.related_order_id
    assert original.related_order_type == "sale_order" and own_order
    other_order = _unrelated_sale(client, db)
    assert other_order != own_order
    before = _business_rows(db)
    wrong = _red_payload(original, related_order_type="sale_order", related_order_id=other_order)
    _assert_rejected(_post_red(client, wrong))
    assert _business_rows(db) == before
    assert db.query(Invoice).filter_by(invoice_no=wrong["invoice_no"]).count() == 0
    assert _sale_detail(client, other_order)["has_invoice"] is False

    # An incomplete redundant relationship must also be rejected, rather than
    # recording a partial type/key pair.
    _assert_rejected(_post_red(client, _red_payload(original, related_order_id=own_order)))
    assert _business_rows(db) == before

    correct = _post_red(client, _red_payload(original, related_order_type="sale_order",
                                           related_order_id=own_order))
    assert correct.status_code == 200, correct.text
    real_id = correct.json()["entity_id"]
    db.expire_all()
    row = db.query(Invoice).filter_by(account_id=get_account_id(), id=real_id).one()
    assert row.related_original_invoice_id == original_id and row.related_order_id == own_order
    assert row.booked_date_l1 is None and row.amount_with_tax_l1 == Decimal("-113")
    recorded = dict(_business_rows(db))
    for table in ("account_moves", "account_move_lines", "stock_moves", "inventory",
                  "sale_orders", "sale_items"):
        assert recorded[table] == dict(before)[table]
    assert _sale_detail(client, other_order)["has_invoice"] is False

    # The same explicit correct relation must not block genuine red posting.
    before_other = _sale_detail(client, other_order)
    other_ids = [m.id for m in db.query(AccountMove).filter_by(source_type="sale_order", source_id=other_order).all()]
    posted = _reverse(client, original_id, real_id)
    assert posted.status_code == 200, posted.text
    db.expire_all()
    assert db.get(Invoice, real_id).booked_date_l1 is not None
    assert _sale_detail(client, other_order) == before_other
    assert [m.id for m in db.query(AccountMove).filter_by(source_type="sale_order", source_id=other_order).all()] == other_ids


def test_pending_red_update_cannot_switch_order_and_may_explicitly_bind_its_own_purchase(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db, quantities=(2,))
    own_order, original_id = original.related_order_id, original.id
    assert original.related_order_type == "purchase_order" and own_order
    unrelated = _unrelated_sale(client, db)
    # A red record may deliberately omit its redundant original document link.
    created = _post_red(client, _red_payload(original, pending=True))
    assert created.status_code == 200, created.text
    red_id = created.json()["entity_id"]
    db.expire_all()
    row = db.get(Invoice, red_id)
    assert row.review_status_l1 == "pending" and row.related_order_id is None
    before = _business_rows(db)
    wrong = client.put(f"/api/invoices/{red_id}", headers=_headers(), json={
        "related_order_type": "sale_order", "related_order_id": unrelated})
    _assert_rejected(wrong)
    assert _business_rows(db) == before
    assert _sale_detail(client, unrelated)["has_invoice"] is False

    # Updating a pending red evidence record to its own real purchase is not a
    # second positive supplement or a purchase-invoice discrepancy.
    wrong_supplier = client.put(f"/api/invoices/{red_id}", headers=_headers(), json={
        "related_order_type": "purchase_order", "related_order_id": own_order,
        "counterparty_name": "合成不相干供应商"})
    assert wrong_supplier.status_code == 422, wrong_supplier.text
    assert wrong_supplier.json()["error"]["code"] == "INVOICE_LINK_SUPPLIER_MISMATCH", wrong_supplier.text
    assert _business_rows(db) == before
    correct = client.put(f"/api/invoices/{red_id}", headers=_headers(), json={
        "related_order_type": "purchase_order", "related_order_id": own_order})
    assert correct.status_code == 200, correct.text
    db.expire_all()
    row = db.get(Invoice, red_id)
    assert row.related_original_invoice_id == original_id and row.related_order_id == own_order
    assert row.review_status_l1 == "pending" and row.booked_date_l1 is None
    after = dict(_business_rows(db))
    for table in ("purchase_orders", "purchase_items", "purchase_invoice_discrepancies",
                  "account_moves", "account_move_lines", "stock_moves", "inventory"):
        assert after[table] == dict(before)[table]


def test_wrong_historical_red_link_is_not_new_authority_to_reverse(client, db):
    _switch_to_general(client)
    original, _ = _sale_invoice(client, db)
    original_id, real_order = original.id, original.related_order_id
    unrelated = _unrelated_sale(client, db)
    valid = _post_red(client, _red_payload(original))
    assert valid.status_code == 200, valid.text
    red_id = valid.json()["entity_id"]
    db.expire_all()
    row = db.get(Invoice, red_id)
    assert row.related_order_id is None and row.booked_date_l1 is None
    _business_rows(db)  # committed source fixture, no pending effects
    # Copy the whole committed synthetic database; the historical edit occurs
    # only as the initial row in the new, independently migrated test copy.
    db.load_history((row, {"related_order_type": "sale_order", "related_order_id": unrelated}))
    corrupted = db.get(Invoice, red_id)
    assert corrupted.related_original_invoice_id == original_id and corrupted.related_order_id == unrelated
    assert real_order != unrelated
    before = _business_rows(db)
    refused = _reverse(client, original_id, red_id)
    _assert_rejected(refused)
    assert _business_rows(db) == before
    assert db.get(Invoice, red_id).booked_date_l1 is None
