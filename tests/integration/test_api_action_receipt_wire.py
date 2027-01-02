"""Real generic action results must be the same facts the source command returned."""
import pytest
from fastapi.encoders import jsonable_encoder
from decimal import Decimal
from tests.factories import api_create_product

from commands import attempt_commands
from tests.helpers import get_account_id, make_headers
from tests.integration.test_frontend_readback_response_contracts import _prepare_sample
from tests.integration.test_ledger_identity import _headers, _new, _physical_snapshot


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("entry", ["inventory_adjust", "sale_return"])
def test_generic_attempt_action_receipts_preserve_actual_source_and_scope(client, db, fresh_tables, monkeypatch, entry):
    source = attempt_commands._result
    received = []

    def capture(*args, **kwargs):
        payload = source(*args, **kwargs)
        received.append(jsonable_encoder(payload))
        return payload

    monkeypatch.setattr(attempt_commands, "_result", capture)
    account_id = get_account_id()
    headers = make_headers(account_id=account_id)
    base = f"/api/business-attempts/{entry}"
    facts = _prepare_sample(client, entry, headers)
    prepared = _ok(client.post(base, headers=headers, json=facts))
    assert prepared == received[-1]
    assert set(prepared) == {"attempt", "created", "replay"}
    assert prepared["created"] is True and prepared["replay"] is False
    ident = prepared["attempt"]["attempt_id"]
    request = f"{base}/{ident}"
    foreign = _new(client, "合成原次响应异账")

    # Foreign scope can neither execute nor remove this original control record.
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    for response in (
        client.post(request + "/execute", headers=_headers(foreign)),
        client.delete(request, headers=_headers(foreign), params={"disposition": "discard_not_recorded"}),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "ORDER_NOT_FOUND"
        assert ident not in response.text
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before

    executed = _ok(client.post(request + "/execute", headers=headers))
    assert executed == received[-1] and executed["replay"] is False
    assert executed["attempt"]["attempt_id"] == ident
    assert executed["attempt"]["state"] == "committed"
    receipt = executed["attempt"]["receipt"]
    if entry == "inventory_adjust":
        original = receipt["original_receipt"]
        assert original["product_id"] == facts["product_id"]
        assert Decimal(original["delta"]) == Decimal("2") and Decimal(original["amount"]) == Decimal("51.00")
        assert original["transition_voucher_id"] > 0 and original["approval_voucher_id"] is None
        assert Decimal(receipt["current"]["quantity"]) == Decimal("3")
    else:
        assert entry == "sale_return" and receipt["order_id"] == facts["order_id"]
        assert receipt["return_id"] > 0 and receipt["move_id"] > 0
    db.rollback()
    posted = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    repeated = _ok(client.post(request + "/execute", headers=headers))
    assert repeated == received[-1] and repeated["replay"] is True
    assert repeated["attempt"] == executed["attempt"]
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == posted

    rejected = client.delete(request, headers=headers, params={"disposition": "discard_not_recorded"})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == posted
    resolved = _ok(client.delete(request, headers=headers, params={"disposition": "acknowledge_recorded"}))
    assert resolved == {"resolved": True, "attempt_id": ident}
    assert _ok(client.get(base, headers=headers)) == {"attempt": None}


def test_inventory_attempt_without_classification_retains_reserved_original_and_zero_writes(client, db, fresh_tables):
    headers = make_headers(account_id=get_account_id())
    product, _ = api_create_product(client, headers, name="合成缺原件盘点回执")
    base = "/api/business-attempts/inventory_adjust"
    facts = {"product_id": product, "quantity": 2, "adjust_date": "2026-06-10",
             "reason": "合成未核实分类盘盈", "unit_cost": 25.5, "approved": False}
    reserved = _ok(client.post(base, headers=headers, json=facts))["attempt"]
    assert reserved["state"] == "reserved"
    ident = reserved["attempt_id"]
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    denied = client.post(f"{base}/{ident}/execute", headers=headers)
    assert denied.status_code == 422, denied.text
    error = denied.json()["error"]
    assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING" and error["data"]["field"] == "inventory_account_code"
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before
    assert _ok(client.get(base, headers=headers)) == {"attempt": reserved}


def test_identity_confirmation_receipt_requires_actual_basis_and_same_account(client, db, fresh_tables, monkeypatch):
    from datetime import date
    import models
    from commands.taxpayer_commands import ConfirmTaxpayerIdentityHandler
    from services.taxpayer_history import _identity_row

    source = ConfirmTaxpayerIdentityHandler.handle
    received = []

    def capture(*args, **kwargs):
        actual = source(*args, **kwargs)
        received.append(jsonable_encoder(actual))
        return actual

    monkeypatch.setattr(ConfirmTaxpayerIdentityHandler, "handle", capture)
    account_id = get_account_id()
    headers = make_headers(account_id=account_id)
    # Explicit legacy inferred evidence, exactly the supported historical case.
    prior = _identity_row(account_id, "small_scale", date(2026, 7, 1),
                          basis="合成旧推断", confirmation_status="unconfirmed", is_initial=False)
    db.add(prior)
    db.commit()
    prior_id = prior.id
    other = _new(client, "合成身份确认异账")
    endpoint = f"/api/accounts/{account_id}/taxpayer-identities/{prior_id}/confirm"
    foreign_endpoint = f"/api/accounts/{other['id']}/taxpayer-identities/{prior_id}/confirm"
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    missing = client.post(endpoint, headers=headers, json={})
    assert missing.status_code == 422
    denied = client.post(foreign_endpoint, headers=_headers(other), json={"basis": "合成确切证据"})
    assert denied.status_code == 422 and denied.json()["error"]["code"] == "VALIDATION_ERROR", denied.text
    assert "record_id" not in denied.json()
    db.rollback()
    assert not received
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before
    result = _ok(client.post(endpoint, headers=headers, json={"basis": "合成确切证据"}))
    assert result == received[-1]
    assert result["record_id"] != prior_id and result["superseded_record_id"] == prior_id
    assert result["account_id"] == account_id and result["basis"] == "合成确切证据"
    assert result["confirmation_status"] == "confirmed"
    db.expire_all()
    old = db.get(models.TaxpayerTypeHistory, prior_id)
    new = db.get(models.TaxpayerTypeHistory, result["record_id"])
    assert old.confirmation_status == "unconfirmed" and old.basis == "合成旧推断"
    assert old.superseded_by_id == new.id
    assert new.confirmation_status == "confirmed" and new.effective_date == old.effective_date
