"""Independent actual HTTP evidence for linked blue invoice boundary handling."""
from decimal import Decimal

import pytest

import models
from factories import api_create_customer
from helpers import get_account_id
from tests.integration.test_invoice_to_sale_order import (
    _business_rows, _except_new_invoice_evidence, _h, _invoice, _post,
)
from tests.integration.test_sale_invoice_coverage import _link, _seed_no_invoice

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("explicit_partner", (None, "original"))
def test_quick_blue_actual_buyer_mismatch(client, db, fresh_tables, explicit_partner):
    payload, oid = _seed_no_invoice(client, db)
    _, _ = api_create_customer(client, _h(), name="独立真实错买方")
    good = _link(payload, oid, quantity=4, rate=Decimal(".01"))
    if explicit_partner is None:
        good["partner_id"] = None
    # No amount/date mismatch; only the actual buyer named on the invoice differs.
    wrong = {**good, "buyer_name": "独立真实错买方"}
    before = _business_rows(db)
    result = _post(client, wrong)
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _business_rows(db) == before
    financial = _except_new_invoice_evidence(db)
    legal = _post(client, good)
    assert legal.status_code == 200, legal.text
    assert _except_new_invoice_evidence(db) == financial


@pytest.mark.parametrize("confirmation_extra", ({}, {"partner_id": None}))
def test_http_extra_confirmation_cannot_authorize_wrong_counterparty(client, db, fresh_tables, confirmation_extra):
    payload, oid = _seed_no_invoice(client, db)
    api_create_customer(client, _h(), name="独立真实错往来")
    good = _link(payload, oid, quantity=4, rate=Decimal(".01"))
    good["partner_id"] = None
    wrong = {**good, "buyer_name":"独立真实错往来", "counterparty_name":"独立真实错往来",
             "confirmed_business":confirmation_extra}
    before = _business_rows(db)
    response = _post(client, wrong)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "原销售客户" in response.json()["error"]["data"]["details"]
    assert _business_rows(db) == before
    response = _post(client, good)
    assert response.status_code == 200, response.text


def test_original_invoice_cannot_be_moved_to_another_real_sale(client,db,fresh_tables):
    template, target = _seed_no_invoice(client, db)
    # Real source invoice and booked order for same customer, smaller than target.
    original = _link(template, target, quantity=4, rate=Decimal(".01"))
    original.update(sale_order_action="auto_create",related_order_type=None,related_order_id=None)
    created = _post(client, original)
    assert created.status_code == 200, created.text
    linked = _invoice(db,get_account_id(),original)
    iid = linked.id
    source_id = linked.related_order_id
    assert source_id != target
    assert db.get(models.SaleOrder,source_id).source_invoice_id == iid
    before = _business_rows(db)
    response = client.put(f"/api/invoices/{iid}",headers=_h(),json={"related_order_type":"sale_order","related_order_id":target})
    assert response.status_code == 409 and response.json()["error"]["code"] == "DATA_INTEGRITY_ERROR",response.text
    assert _business_rows(db) == before
    db.load_history((linked,{"related_order_type":None,"related_order_id":None}))
    # Acquire current actual session before snapshot.
    assert client.get(f"/api/invoices/{iid}",headers=_h()).status_code == 200
    assert db.get(models.SaleOrder,source_id).source_invoice_id == iid
    before = _business_rows(db)
    wrong = client.put(f"/api/invoices/{iid}",headers=_h(),json={"related_order_type":"sale_order","related_order_id":target})
    assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "DATA_INTEGRITY_ERROR",wrong.text
    assert _business_rows(db) == before

def test_ordinary_create_without_separate_face_buyer_preserves_legal_counterparty(client, db, fresh_tables):
    payload, oid = _seed_no_invoice(client, db)
    good = _link(payload, oid, quantity=4, rate=Decimal(".01"))
    good.pop("buyer_name")
    good.pop("seller_name")
    good["amount_without_tax"] = "400"
    wrong = {**good, "counterparty_name": "不属于原单的客户", "partner_id": None}
    before = _business_rows(db)
    rejected = client.post("/api/invoices", headers=_h(), json=wrong)
    assert rejected.status_code == 422 and "原销售客户" in rejected.text,rejected.text
    assert _business_rows(db) == before
    financial = _except_new_invoice_evidence(db)
    accepted = client.post("/api/invoices", headers=_h(), json=good)
    assert accepted.status_code == 200,accepted.text
    assert accepted.json()["data"]["related_order_id"] == oid
    assert _except_new_invoice_evidence(db) == financial
