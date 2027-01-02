"""Real edit-read receipt must not trust unscoped historical master relationships."""
import logging
from decimal import Decimal as D
import uuid

import pytest

import models
from factories import api_create_product
from tests.integration.test_report_trace_invoice_master_scope import _sale
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _rejected, _scope, _snapshot,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _edit(client, scope, order_id):
    return client.get(f"/api/sales/{order_id}/edit", headers=scope)


def _positive(client, scope, facts):
    data = _ok(_edit(client, scope, facts["order_id"]))
    assert data["id"] == facts["order_id"]
    assert data["customer_id"] == facts["customer_id"] and data["customer_name"] == facts["customer_name"]
    item, = data["items"]
    assert item["product_id"] == facts["product_id"] and item["product_name"] == facts["product_name"]
    assert item["quantity"] == 1 and D(str(item["total_price"])) == facts["net"]
    assert D(str(data["total_price"])) == facts["net"] * D("1.01")
    assert data["status"] == "completed" and data["can_edit"] is False
    assert data["customer_locked"] is True and data["line_lock_reason"]
    return data


def _relation(db, facts, role):
    if role == "product":
        model = models.SaleItem
        row, = db.get(models.SaleOrder, facts["order_id"]).items
        return model, row.id, "product_id"
    return models.SaleOrder, facts["order_id"], "customer_id"


@pytest.mark.parametrize("role", ["product", "customer"])
def test_edit_rejects_actual_foreign_master_in_historical_copy(client, db, role):
    a = _scope(client)
    b = _another_book(client, a, f"sale-edit-{role}")
    own = _sale(client, db, a, "A", D("100.00"))
    other = _sale(client, db, b, "B", D("301.00"))
    _positive(client, a, own)
    _positive(client, b, other)
    denied = _edit(client, a, other["order_id"])
    assert denied.status_code == 404, denied.text
    assert denied.json()["error"]["code"] == "ORDER_NOT_FOUND"
    db.rollback()
    original_engine = db.get_bind()
    original = _snapshot(original_engine)
    model, identity, field = _relation(db, own, role)
    row = db.get(model, identity)
    assert getattr(row, field) == own[field] != other[field]
    db.load_history((row, {field: other[field]}))
    assert db.get_bind() is not original_engine
    assert _snapshot(original_engine) == original
    assert getattr(db.get(model, identity), field) == other[field]
    with db.get_bind().connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    db.rollback()
    assert _scope(client) == a and _scope(client, other["account_id"]) == b
    before = _snapshot(db.get_bind())
    response = _edit(client, a, own["order_id"])
    observed = {"role": role, "status": response.status_code}
    if response.status_code == 200:
        body = response.json()
        observed.update(customer_name=body["customer_name"],
                        product_name=body["items"][0]["product_name"],
                        amount=body["total_price"], can_edit=body["can_edit"])
    logger.info("FOREIGN_SALE_EDIT %r", (observed,))
    _positive(client, b, other)
    assert _snapshot(db.get_bind()) == before
    assert _snapshot(original_engine) == original
    assert response.status_code == 409, observed
    _rejected(response)
    assert ("商品" if role == "product" else "客户") in response.text
    assert other["product_name"] not in response.text and other["customer_name"] not in response.text


@pytest.mark.parametrize("role", ["product", "customer"])
def test_edit_missing_nonnull_master_is_not_a_normal_empty_label(client, db, role):
    a = _scope(client)
    own = _sale(client, db, a, "A", D("100.00"))
    _positive(client, a, own)
    db.rollback()
    original_engine = db.get_bind()
    original = _snapshot(original_engine)
    model, identity, field = _relation(db, own, role)
    master = models.Product if role == "product" else models.Customer
    missing_id = max(record.id for record in db.query(master.id).all()) + 1000
    assert db.get(master, missing_id) is None
    db.load_history((db.get(model, identity), {field: missing_id}))
    assert _snapshot(original_engine) == original
    assert getattr(db.get(model, identity), field) == missing_id
    with db.get_bind().connect() as conn:
        # This is deliberately orphaned history, not a valid new business
        # write. Confirm the real broken FK is present in the copied DB.
        violations = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        assert any(row[0] == model.__tablename__ and row[1] == identity for row in violations), violations
    db.rollback()
    assert _scope(client) == a
    before = _snapshot(db.get_bind())
    response = _edit(client, a, own["order_id"])
    assert _snapshot(db.get_bind()) == before
    assert _snapshot(original_engine) == original
    _rejected(response)
    assert ("商品" if role == "product" else "客户") in response.text


def test_edit_real_null_customer_anonymous_sale_remains_readable(client, db):
    scope = _scope(client)
    product_id, _ = api_create_product(client, scope, name="合成散客服务", track_inventory=False)
    created = _ok(client.post("/api/sales/no-invoice", headers=scope, json={
        "customer_id": None, "business_date": "2026-03-10",
        "payment_status": "unpaid", "items": [{"product_id": product_id, "quantity": 1,
            "gross_unit_price": "101.00"}], "idempotency_key": uuid.uuid4().hex,
    }))
    sale_id = created["data"]["sale_id"]
    data = _ok(_edit(client, scope, sale_id))
    assert data["customer_id"] is None and data["customer_name"] == "散客"
    assert data["items"][0]["product_id"] == product_id
    assert data["items"][0]["product_name"] == "合成散客服务"
    assert D(str(data["total_price"])) == D("101") and data["can_edit"] is False
    db.rollback()
    before = _snapshot(db.get_bind())
    assert _ok(_edit(client, scope, sale_id)) == data
    assert _snapshot(db.get_bind()) == before
