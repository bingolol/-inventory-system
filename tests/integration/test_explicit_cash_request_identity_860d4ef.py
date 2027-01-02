"""Equal actual cash movements are distinct if callers give different request identities."""
from decimal import Decimal

import pytest

import models
from models_finance import AccountMove
from tests.integration.test_cash_entry_parity import (
    HEADERS, _create_expense, _create_sale, _mcp_payload, _payment_payload,
    _receipt_payload, _seed_bank, _set_account, authenticated_cash_mcp,  # noqa: F401
)
from tests.integration.test_mcp_protocol_layer import _call, _payload
from tests.integration.test_purchase_invoice_linked_advance_result import _physical, _snapshot


@pytest.mark.parametrize("kind", ["receipt", "payment"])
@pytest.mark.parametrize("suffix", ["#A", "#1"])
@pytest.mark.parametrize("suffix_first", [True, False])
def test_independent_keys_never_coalesce_even_when_cash_facts_equal(
        client, db, authenticated_cash_mcp, kind, suffix, suffix_first):
    entity_id = _create_sale(client) if kind == "receipt" else _create_expense(client)
    bank_id = _seed_bank(client)
    model = models.Receipt if kind == "receipt" else models.Payment
    path = "/api/receipts" if kind == "receipt" else "/api/payments"
    http_payload = _receipt_payload if kind == "receipt" else _payment_payload
    _set_account()
    keys = (["actual-slip" + suffix, "actual-slip"] if suffix_first
            else ["actual-slip", "actual-slip" + suffix])
    assert keys[0] != keys[1]
    opening_balance = db.get(models.BankAccount, bank_id).balance_l4
    first = client.post(path, headers=HEADERS, json=http_payload(
        entity_id, bank_account_id=bank_id, idempotency_key=keys[0]))
    assert first.status_code == 200, first.text
    first_id = first.json()["entity_id"]
    second_response = _call("create_" + kind, _mcp_payload(
        kind, entity_id, bank_account_id=bank_id, idempotency_key=keys[1]))
    second = _payload(second_response)
    assert not second_response.isError and second["ok"], second
    second_id = second["result"]["entity_id"]
    db.expire_all()
    actual = db.query(model).filter_by(account_id=1).order_by(model.id).all()
    assert {row.id for row in actual} == {first_id, second_id} and len(actual) == 2, (
        keys, first_id, second_id, [(row.id, row.idempotency_key, row.amount_l1) for row in actual], second)
    assert first_id != second_id
    assert all(row.amount_l1 == Decimal("40.00") for row in actual)
    assert len({row.bank_transaction_id for row in actual}) == 2
    assert db.query(AccountMove).filter(AccountMove.source_type == kind, AccountMove.source_id.in_(
        [first_id, second_id]), AccountMove.is_reversal.is_(False)).count() == 2
    delta = Decimal(80) if kind == "receipt" else Decimal(-80)
    assert db.get(models.BankAccount, bank_id).balance_l4 == opening_balance + delta
    before = _snapshot(db)
    for key, expected in zip(keys, (first_id, second_id), strict=True):
        replay = client.post(path, headers=HEADERS, json=http_payload(
            entity_id, bank_account_id=bank_id, idempotency_key=key))
        assert replay.status_code == 200 and replay.json()["entity_id"] == expected, replay.text
        replay_mcp = _call("create_" + kind, _mcp_payload(
            kind, entity_id, bank_account_id=bank_id, idempotency_key=key))
        result = _payload(replay_mcp)
        assert not replay_mcp.isError and result["result"]["entity_id"] == expected, result
        assert _snapshot(db) == before


def _assert_rejected_all_entries(client, db, kind, path, payload, mcp_payload, status, original_id):
    before = _snapshot(db)
    http = client.post(path, headers=HEADERS, json=payload)
    assert http.status_code == 409, http.text
    error = http.json()["error"]
    assert error["code"] == "DUPLICATE_ENTRY" and error["data"]["status"] == status, error
    assert error["data"][kind + "_id"] == original_id
    assert _snapshot(db) == before
    for dry_run in (True, False):
        response = _call("create_" + kind, {**mcp_payload, "dry_run": dry_run})
        body = _payload(response)
        assert response.isError and body["error"]["code"] == "DUPLICATE_ENTRY", body
        assert body["error"]["data"]["status"] == status
        assert body["error"]["data"][kind + "_id"] == original_id
        assert _snapshot(db) == before


@pytest.mark.parametrize("kind,key_field", [
    ("receipt", "idempotency_key"), ("payment", "idempotency_key"),
    ("payment", "client_request_id_l1"),
])
def test_reversed_explicit_identity_requires_new_request_and_preserves_actual_legacy_ambiguity(
        client, db, authenticated_cash_mcp, kind, key_field):
    entity_id = _create_sale(client) if kind == "receipt" else _create_expense(client)
    bank_id = _seed_bank(client)
    model = models.Receipt if kind == "receipt" else models.Payment
    http_payload = _receipt_payload if kind == "receipt" else _payment_payload
    path = "/api/receipts" if kind == "receipt" else "/api/payments"
    _set_account()

    facts = http_payload(entity_id, bank_account_id=bank_id, **{key_field: "original-slip"})
    original_mcp = _mcp_payload(kind, entity_id, bank_account_id=bank_id, **{key_field: "original-slip"})
    opening = db.get(models.BankAccount, bank_id).balance_l4
    created = client.post(path, headers=HEADERS, json=facts)
    assert created.status_code == 200, created.text
    original_id = created.json()["entity_id"]
    reversal = client.post(f"{path}/{original_id}/reverse", headers=HEADERS)
    assert reversal.status_code == 200, reversal.text
    db.expire_all()
    assert db.get(models.BankAccount, bank_id).balance_l4 == opening
    assert db.query(model).filter(model.amount_l1 < 0).count() == 1
    _assert_rejected_all_entries(client, db, kind, path, facts, original_mcp, "reversed", original_id)

    # A different confirmed cash movement can legitimately use a number that
    # looks like the old auto-generated generation. It must be distinguished.
    independent = {**facts, key_field: "original-slip#1"}
    independent_mcp = {**original_mcp, key_field: "original-slip#1"}
    trial = _call("create_" + kind, {**independent_mcp, "dry_run": True})
    preview = _payload(trial)
    assert not trial.isError and preview["dry_run"] is True, preview
    assert preview.get("status") != "already_recorded"
    response = _call("create_" + kind, independent_mcp)
    posted = _payload(response)
    assert not response.isError and posted["ok"], posted
    new_id = posted["result"]["entity_id"]
    assert new_id != original_id
    db.expire_all()
    new = db.get(model, new_id)
    assert new.amount_l1 == Decimal("40") and new.bank_transaction_id is not None
    assert db.query(AccountMove).filter_by(source_type=kind, source_id=new_id,
                                          is_reversal=False, state="posted").count() == 1
    assert db.get(models.BankAccount, bank_id).balance_l4 == opening + (
        Decimal("40") if kind == "receipt" else Decimal("-40"))
    before = _snapshot(db)
    repeat = client.post(path, headers=HEADERS, json=independent)
    assert repeat.status_code == 200 and repeat.json()["entity_id"] == new_id, repeat.text
    assert _snapshot(db) == before
    _assert_rejected_all_entries(client, db, kind, path, facts, original_mcp, "reversed", original_id)

    if key_field == "client_request_id_l1":
        # This historic alias has its own persisted, unique exact raw request,
        # proving it is independent even in the old generation-shaped namespace.
        db.expire_all()
        assert db.get(model, new_id).client_request_id_l1 == "original-slip#1"
        assert db.get(model, new_id).idempotency_key == "client:original-slip#1"
    else:
        assert db.get(model, new_id).idempotency_key.startswith("literal:cash:")
        # A separate historical-installation fixture imports the old ambiguous
        # key spelling while preserving every actual source and reversed parent.
        original_engine = db.get_bind()
        original_physical = _snapshot(db)
        db.load_history((db.get(model, new_id), {"idempotency_key": "key:original-slip#1"}))
        assert db.get(model, new_id).idempotency_key == "key:original-slip#1"
        # A history copy has a new database identity; log in before checking
        # that the rejected operation leaves every physical table unchanged.
        assert client.get("/api/accounts").status_code == 200
        _assert_rejected_all_entries(client, db, kind, path, independent, independent_mcp,
                                     "ambiguous_legacy_key", new_id)
        assert _physical(original_engine) == original_physical
