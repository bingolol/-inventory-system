"""Isolated audit probes: actual authorized receipts/payments before a historical copy."""
from decimal import Decimal
import pytest
import models
from helpers import get_account_id, get_entity_id, uniq
from models_finance import AccountMove, AccountMoveLine
from tests.integration.test_atomic_no_invoice_receipt import setup  # noqa: F401
from tests.integration.test_cash_entry_parity import _create_expense, _seed_bank, _payment_payload, HEADERS
from tests.integration.test_mcp_receipt_calendar import _facts
from tests.integration.test_mcp_ai_receipt_scope import _receipt_call
from tests.integration.test_ledger_identity import _physical_snapshot


def _business(engine):
    return _physical_snapshot(engine, omit=("operation_logs", "audit_logs", "auth_audit_logs"))


def _real_receipt(client, db, setup):
    _, headers, _ = setup
    facts = dict(_facts(client, setup, True), receipt_date="2026-06-05")
    response = client.post("/api/receipts", headers=headers, json=facts)
    assert response.status_code == 200, response.text
    rid = get_entity_id(response.json())
    db.expire_all()
    row = db.get(models.Receipt, rid)
    assert row.account_id == get_account_id() and row.bank_transaction_id
    move = db.query(AccountMove).filter_by(source_type="receipt", source_id=rid,
                                           is_reversal=False, state="posted").one()
    return headers, facts, row, move


def test_legacy_mcp_receipt_replay_requires_actual_bank_original(client, db, setup):
    headers, facts, row, _move = _real_receipt(client, db, setup)
    rid = row.id
    legacy = dict(facts, receipt_date="2026-06-05T17:05:01Z")
    source_engine = db.get_bind()
    original = _business(source_engine)
    positive = [_receipt_call(legacy, dry) for dry in (True, False)]
    assert positive[0]["receipt_id"] == rid
    assert positive[1]["result"]["entity_id"] == rid
    assert _business(source_engine) == original

    # Physical historical copy alone loses the source link, not the real source.
    db.load_history((row, {"bank_transaction_id": None}))
    assert _business(source_engine) == original
    assert client.get("/api/accounts").status_code == 200
    copy_engine = db.get_bind()
    before = _business(copy_engine)
    formal = client.post("/api/receipts", headers=headers, json=facts)
    mcp = [_receipt_call(legacy, dry) for dry in (True, False)]
    assert _business(copy_engine) == before
    assert _business(source_engine) == original
    assert formal.status_code in (409, 422), formal.text
    assert all(reply.get("error") for reply in mcp), mcp


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_cash_replay_rejects_original_voucher_wrong_balanced_amount(client, db, setup, kind):
    if kind == "receipt":
        headers, facts, row, move = _real_receipt(client, db, setup)
        assert isinstance(row, models.Receipt) and move.source_id == row.id
    else:
        assert kind == "payment"
        headers = HEADERS
        expense = _create_expense(client)
        bank = _seed_bank(client)
        facts = _payment_payload(expense, bank_account_id=bank, idempotency_key=uniq("audit-original-payment"))
        response = client.post("/api/payments", headers=headers, json=facts)
        assert response.status_code == 200, response.text
        row = db.get(models.Payment, get_entity_id(response.json()))
        assert row.account_id == get_account_id() and row.bank_transaction_id
        move = db.query(AccountMove).filter_by(source_type="payment", source_id=row.id,
                                               is_reversal=False, state="posted").one()
    route = "/api/receipts" if kind == "receipt" else "/api/payments"
    rid = row.id
    prior = client.post(route, headers=headers, json=facts)
    assert prior.status_code == 200 and get_entity_id(prior.json()) == rid, prior.text
    db.expire_all()
    move = db.get(AccountMove, move.id)
    lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
    amount = row.amount_l1
    assert sum(line.debit_l2 for line in lines) == sum(line.credit_l2 for line in lines) == amount
    updates = []
    for line in lines:
        fields = {}
        if line.debit_l2:
            assert line.debit_l2 == amount
            fields["debit_l2"] = amount - Decimal("1")
        if line.credit_l2:
            assert line.credit_l2 == amount
            fields["credit_l2"] = amount - Decimal("1")
        if fields:
            updates.append((line, fields))
    assert len(updates) == 2
    source_engine = db.get_bind()
    original = _business(source_engine)
    db.load_history(*updates)
    assert _business(source_engine) == original
    assert client.get("/api/accounts").status_code == 200
    copy_engine = db.get_bind()
    before = _business(copy_engine)
    actual_lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
    assert sum(l.debit_l2 for l in actual_lines) == sum(l.credit_l2 for l in actual_lines) == amount - 1
    response = client.post(route, headers=headers, json=facts)
    assert _business(copy_engine) == before
    assert _business(source_engine) == original
    assert response.status_code in (409, 422), response.text
    # A formal reverse must not use the detached amount to create a mismatched
    # bank mirror and ledger mirror either.
    reverse = client.post(f"{route}/{rid}/reverse", headers=headers)
    assert reverse.status_code in (409, 422), reverse.text
    assert reverse.json()["error"]["code"] == "DATA_INTEGRITY_ERROR"
    assert _business(copy_engine) == before
    assert _business(source_engine) == original



def test_verified_receipt_replay_cannot_claim_foreign_bank_from_legacy_row(client, db, setup):
    from factories import api_create_bank_account
    from helpers import make_headers
    from tests.integration.test_ledger_identity import _new, _headers

    headers, facts, row, _move = _real_receipt(client, db, setup)
    other = _new(client, "other-cash-source")
    other_headers = {**make_headers(account_id=other["id"]), **_headers(other)}
    foreign_bank, _ = api_create_bank_account(client, other_headers, name="合成另一账银行")
    db.expire_all()
    rid = row.id
    transaction = db.get(models.BankTransaction, row.bank_transaction_id)
    source_engine = db.get_bind()
    original = _business(source_engine)
    db.load_history((row, {"bank_account_id": foreign_bank}),
                    (transaction, {"bank_account_id": foreign_bank}))
    assert _business(source_engine) == original
    assert client.get("/api/accounts").status_code == 200
    before = _business(db.get_bind())
    isolated = {**facts, "bank_account_id": foreign_bank}
    response = client.post("/api/receipts", headers=headers, json=isolated)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "DATA_INTEGRITY_ERROR"
    for dry in (True, False):
        denied = _receipt_call(isolated, dry)
        assert denied["error"]["code"] == "DATA_INTEGRITY_ERROR", denied
    assert db.get(models.Receipt, rid).bank_account_id == foreign_bank
    assert _business(db.get_bind()) == before and _business(source_engine) == original
