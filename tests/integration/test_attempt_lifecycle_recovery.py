"""Report 07: actual HTTP operations with independent synthetic-ledger proofs."""
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from models_facts import PendingNoInvoiceAttempt
from models_finance import AccountMove, Ledger
from test_support.auth import ensure_test_user, issue_test_token

pytestmark = pytest.mark.integration
BASE = "/api/sales/no-invoice/attempt"  # actual web client endpoint


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def setup_sale(client, db):
    admin = ensure_test_user(db, username="lifecycle-review-admin")
    auth = {"Authorization": f"Bearer {issue_test_token(db, admin)}"}
    account = ok(client.post("/api/accounts", headers=auth, json={
        "name": "原次生命周期合成账", "code": "qa-" + uuid4().hex[:8], "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "employee_count": 1, "total_assets": 0,
    }))
    account_id = account["id"]

    def bind():
        a = next(row for row in ok(client.get("/api/accounts", headers=auth)) if row["id"] == account_id)
        return {**auth, "X-Account-ID": str(a["id"]), "X-Ledger-UID": a["ledger_uid"],
                "X-Ledger-Revision": str(a["lifecycle_revision"]), "X-Ledger-Grant": a["membership_generation"]}

    headers = bind()
    product = ok(client.post("/api/products", headers=headers, json={
        "name": "合成维修服务", "sku": "T07", "min_stock": 0, "initial_stock": 0,
        "unit": "次", "purchase_price": 0, "sale_price": 100, "track_inventory": False,
        "category": "测试",
    }))
    customer = ok(client.post("/api/customers", headers=headers, json={
        "name": "合成客户", "confirm_duplicate_name": True,
    }))
    sale = {
        "customer_id": customer.get("id") or customer["entity_id"],
        "business_date": "2026-08-02", "payment_status": "unpaid",
        "items": [{"product_id": product.get("id") or product["entity_id"], "quantity": 1,
                   "gross_unit_price": "100.00"}],
        "notes": "仅在该测试账写入", "idempotency_key": "client-synthetic-retry-key",
    }
    return account_id, bind, headers, sale


def switch(client, account_id, bind, headers, state):
    ok(client.post(f"/api/accounts/{account_id}/lifecycle", headers=headers,
                   json={"state": state, "reason": "合成账停启回归", "confirm_reenable": True}))
    return bind()


def facts(db, account_id):
    db.expire_all()
    ledger = db.query(Ledger).join(models.Account, Ledger.account_uid == models.Account.ledger_uid).filter(
        models.Account.id == account_id).one()
    orders = db.query(models.SaleOrder).filter_by(account_id=account_id).all()
    moves = db.query(AccountMove).filter_by(ledger_id=ledger.id).all()
    return orders, moves


def confirmation(attempt, disposition=None):
    params = {"reconfirm_original": True, "review_fingerprint": attempt["review_fingerprint"]}
    if disposition:
        params["disposition"] = disposition
    return params


def test_disable_reenable_unrecorded_only_explicit_discard_and_new_sale(client, db, fresh_tables):
    account, bind, old_headers, sale = setup_sale(client, db)
    original = ok(client.post(BASE, headers=old_headers, json=sale))["attempt"]
    attempt_id = original["attempt_id"]
    path = f"{BASE}/{attempt_id}"
    row = db.get(PendingNoInvoiceAttempt, attempt_id)
    original_key, original_fp = row.request_key, row.request_fingerprint
    assert facts(db, account) == ([], [])

    disabled = switch(client, account, bind, old_headers, "disabled")
    for response in (
        client.post(path + "/execute", headers=disabled, params=confirmation(original)),
        client.delete(path, headers=disabled, params=confirmation(original, "discard_not_recorded")),
    ):
        assert response.status_code >= 400, response.text
    headers = switch(client, account, bind, disabled, "active")
    reviewed = ok(client.get(BASE, headers=headers))["attempt"]
    assert reviewed["scope_state"] == "lifecycle_changed"
    assert reviewed["requires_reauthorization"] and reviewed["can_discard_not_recorded"]
    assert reviewed["attempt_id"] == attempt_id and reviewed["review_fingerprint"] != original_fp
    assert ok(client.get("/api/business-attempts/sale", headers=headers))["attempt"] == reviewed
    assert reviewed["review"]["items"][0]["gross_unit_price"] in ("100.00", 100)

    # Stale account generation, stale confirmation, missing confirmation, and
    # even freshly reviewed old execution must all fail without a financial write.
    for response in (
        client.delete(path, headers=old_headers, params=confirmation(reviewed, "discard_not_recorded")),
        client.delete(path, headers=headers, params=confirmation(original, "discard_not_recorded")),
        client.delete(path, headers=headers, params={"disposition": "discard_not_recorded"}),
        client.post(path + "/execute", headers=headers, params=confirmation(reviewed)),
    ):
        assert response.status_code >= 400, response.text
    other = ensure_test_user(db, username="lifecycle-other", account_id=account)
    other_headers = {**headers, "Authorization": f"Bearer {issue_test_token(db, other)}"}
    assert ok(client.get(BASE, headers=other_headers))["attempt"] is None
    assert client.delete(path, headers=other_headers,
                         params=confirmation(reviewed, "discard_not_recorded")).status_code == 404

    assert facts(db, account) == ([], [])
    sale["items"][0]["gross_unit_price"] = "188.00"
    assert client.post(BASE, headers=headers, json=sale).status_code == 409

    ok(client.delete(path, headers=headers, params=confirmation(reviewed, "discard_not_recorded")))
    db.expire_all()
    assert db.get(PendingNoInvoiceAttempt, attempt_id) is None
    trail = db.query(models.OperationLog).filter_by(
        account_id=account, operation="resolve_business_attempt").one().business_source
    assert trail["attempt_id"] == attempt_id and trail["request_key"] == original_key
    assert trail["request_fingerprint"] == original_fp and trail["unrecorded_verified"] is True
    assert trail["disposition"] == "discard_not_recorded"
    assert trail["source_lifecycle_revision"] < trail["reviewed_lifecycle_revision"]
    visible = ok(client.get("/api/logs", headers=headers, params={"operation": "resolve_business_attempt"}))
    assert visible["total"] == 1 and attempt_id in visible["items"][0]["detail"]
    assert "明确放弃经核实未入账原次" in visible["items"][0]["detail"]
    assert db.query(models.OperationLog).filter_by(account_id=account, operation="prepare_business_attempt").count() == 1
    assert facts(db, account) == ([], [])
    assert client.delete(path, headers=headers,
                         params=confirmation(reviewed, "discard_not_recorded")).status_code == 404
    new = ok(client.post(BASE, headers=headers, json=sale))["attempt"]
    new_id = new["attempt_id"]
    assert new_id != attempt_id and new["scope_state"] == "current"
    assert client.post(path + "/execute", headers=headers, params=confirmation(reviewed)).status_code == 404
    assert db.get(PendingNoInvoiceAttempt, new_id).request_key != original_key
    assert ok(client.post(BASE, headers=headers, json=sale))["replay"] is True
    result = ok(client.post(f"{BASE}/{new_id}/execute", headers=headers))
    replay = ok(client.post(f"{BASE}/{new_id}/execute", headers=headers))
    assert not result["replay"] and replay["replay"]
    assert result["attempt"]["receipt"] == replay["attempt"]["receipt"]
    orders, moves = facts(db, account)
    assert len(orders) == len(moves) == 1
    assert orders[0].total_price_l1 == Decimal("188.00")
    assert orders[0].idempotency_key != original_key
    assert moves[0].state == "posted" and moves[0].source_id == orders[0].id
    assert moves[0].amount_total_l2 == Decimal("188.00")


def test_disable_reenable_committed_receipt_cannot_be_discarded(client, db, fresh_tables):
    account, bind, headers, sale = setup_sale(client, db)
    original = ok(client.post(BASE, headers=headers, json=sale))["attempt"]
    path = f"{BASE}/{original['attempt_id']}"
    receipt = ok(client.post(path + "/execute", headers=headers))["attempt"]["receipt"]
    orders, moves = facts(db, account)
    ids = (orders[0].id, moves[0].id)
    headers = switch(client, account, bind, headers, "disabled")
    headers = switch(client, account, bind, headers, "active")
    reviewed = ok(client.get(BASE, headers=headers))["attempt"]
    assert reviewed["state"] == "committed" and reviewed["scope_state"] == "lifecycle_changed"
    assert reviewed["receipt"] == receipt
    assert client.delete(path, headers=headers,
                         params=confirmation(reviewed, "discard_not_recorded")).status_code in (400, 422)
    replay = ok(client.post(path + "/execute", headers=headers, params=confirmation(reviewed)))
    assert replay["replay"] and replay["attempt"]["receipt"] == receipt
    # Acknowledging an already-recorded result is separate from discarding an
    # unrecorded request; only explicit fresh review may release its control slot.
    assert client.delete(path, headers=headers,
                         params=confirmation(original, "acknowledge_recorded")).status_code in (400, 422)
    ok(client.delete(path, headers=headers, params=confirmation(reviewed, "acknowledge_recorded")))
    orders, moves = facts(db, account)
    assert len(orders) == len(moves) == 1
    assert (orders[0].id, moves[0].id) == ids
    assert moves[0].state == "posted" and orders[0].total_price_l1 == Decimal("100.00")
    trail = db.query(models.OperationLog).filter_by(
        account_id=account, operation="resolve_business_attempt").one().business_source
    assert trail["disposition"] == "acknowledge_recorded"
    assert trail["unrecorded_verified"] is False and trail["result_order_id"] == ids[0]


def test_stale_reserved_control_with_actual_source_cannot_be_discarded(client, db, fresh_tables):
    account, bind, headers, sale = setup_sale(client, db)
    old = ok(client.post(BASE, headers=headers, json=sale))["attempt"]
    path = f"{BASE}/{old['attempt_id']}"
    request_key = db.get(PendingNoInvoiceAttempt, old["attempt_id"]).request_key
    # Independent actual business endpoint supplies a real source with the same
    # key; the control row still appears unposted. Never erase that evidence.
    ok(client.post("/api/sales/no-invoice", headers=headers,
                   json={**sale, "idempotency_key": request_key}))
    orders, moves = facts(db, account)
    assert len(orders) == len(moves) == 1
    headers = switch(client, account, bind, headers, "disabled")
    headers = switch(client, account, bind, headers, "active")
    reviewed = ok(client.get(BASE, headers=headers))["attempt"]
    assert reviewed["state"] == "needs_review" and reviewed["can_discard_not_recorded"] is False
    assert client.delete(path, headers=headers,
                         params=confirmation(reviewed, "discard_not_recorded")).status_code in (400, 422)
    assert client.post(path+"/execute", headers=headers, params=confirmation(reviewed)).status_code in (400, 422)
    assert db.get(PendingNoInvoiceAttempt, old["attempt_id"]) is not None
    orders, moves = facts(db, account)
    assert len(orders) == len(moves) == 1 and orders[0].idempotency_key == request_key
    assert moves[0].state == "posted"
