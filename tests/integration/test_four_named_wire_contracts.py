"""Actual authorized original rows, not a generated response fixture."""
from decimal import Decimal
import os
import uuid

import pytest

import models
from models_attachments import BusinessImageAttachment
from models_finance import AccountMove
from tests.integration.test_ledger_identity import _new, _scoped
from tests.integration.test_t1_attachment_authority import _PNG
from tests.integration.test_unallocated_repayment import (
    H, HU, UNALLOCATED_URL, _create_advance, _record_outflow, _seed_bank,
)
from tests.integration.test_repayment_allocation import _allocate
from tests.integration.test_expense_idempotency import _payload as expense_payload

OLD_WIRE = os.environ.get("FOUR_OLD_WIRE") == "1"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _new_personal(client):
    key = f"personal-proof-{uuid.uuid4().hex[:8]}"
    response = client.post("/api/accounts", json={
        "name": key, "code": key, "type": "personal", "taxpayer_type": "small_scale",
        "urban_tax_rate_tier": "county",
    })
    assert response.status_code == 200, response.text
    return response.json()


def _money(value):
    return Decimal(str(value)).quantize(Decimal("0.01"))


def test_personal_advance_named_reads_exact_facts_and_cross_account(client, db):
    bank = _seed_bank(client, Decimal("50000"))
    advance = _create_advance(client, Decimal("7000"), "虚构垫付甲")
    _create_advance(client, Decimal("5000"), "虚构垫付乙")
    tx = _record_outflow(client, bank, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    original = db.query(models.PersonalAdvanceRepayment).filter_by(
        account_id=1, bank_transaction_id=tx).one()
    repayment_id = original.id
    _allocate(client, repayment_id, [(advance, Decimal("4000"))])
    other = _new(client, "advances-named-foreign")

    def state():
        db.expire_all()
        return (db.query(AccountMove).count(), db.query(models.BankTransaction).count(),
                tuple((row.id, row.paid_amount_l4) for row in
                      db.query(models.PersonalAdvance).order_by(models.PersonalAdvance.id)),
                db.get(models.BankAccount, bank).balance_l4,
                db.get(models.PersonalAdvanceRepayment, repayment_id).is_reversed)

    before = state()
    total_response = client.get("/api/personal-advances/totals", headers=H)
    assert total_response.status_code == 200, total_response.text
    totals = total_response.json()
    expected = {"total_amount": 12000, "paid_amount": 4000, "remaining_amount": 8000,
                "pending_repayment_amount": 6000, "remaining_after_pending": 2000}
    assert set(totals) == set(expected)
    assert all(type(totals[k]) is float and _money(totals[k]) == Decimal(v)
               for k, v in expected.items())
    listing = client.get(UNALLOCATED_URL, headers=H)
    assert listing.status_code == 200, listing.text
    row, = listing.json()
    assert row["id"] == repayment_id and row["account_id"] == 1
    assert row["advance_id"] is None and row["is_reversed"] is False
    assert row["allocation_status"] == "pending"
    assert row["bank_transaction_id"] == tx and row["bank_account_id"] == bank
    assert row["amount"] == "10000.00" and _money(row["amount"]) == original.amount_l1
    assert row["repayment_date"] == original.repayment_date_l1.isoformat()
    assert row["description"] == original.description
    assert isinstance(row["warnings"], list) and row["warnings"] and all(
        isinstance(value, str) for value in row["warnings"])
    assert row["created_at"] == original.created_at.isoformat()
    assert row["reversed_at"] is None
    assert set(row) == {"id", "account_id", "advance_id", "amount", "repayment_date",
                        "bank_account_id", "bank_transaction_id", "description", "allocation_status",
                        "is_reversed", "reversed_at", "created_at", "warnings"}
    foreign_total = _scoped(client, "GET", "/api/personal-advances/totals", other)
    foreign_rows = _scoped(client, "GET", UNALLOCATED_URL, other)
    assert foreign_total.status_code == foreign_rows.status_code == 200
    assert set(foreign_total.json()) == set(expected)
    assert all(type(v) is float and _money(v) == 0 for v in foreign_total.json().values())
    assert foreign_rows.json() == []
    assert state() == before


def test_expense_named_create_full_original_and_replay_wire(client, db):
    request_id = f"four-named-expense-{uuid.uuid4().hex}"
    description = f"合成具名费用-{uuid.uuid4().hex[:6]}"
    payload = expense_payload(request_id=request_id, description=description)
    first = client.post("/api/expenses", headers=H, json=payload)
    assert first.status_code == 200, first.text
    receipt = first.json()
    ident = receipt["entity_id"]
    second = client.post("/api/expenses", headers=H, json=payload)
    assert second.status_code == 200, second.text
    replay = second.json()
    root_keys = {"success", "operation", "entity_type", "entity_id", "summary", "changes", "ai_hint", "data"}
    data_keys = {"id", "account_id", "category", "functional_category", "amount", "expense_date",
                 "has_invoice", "payment_method", "payment_status", "description", "image_url",
                 "request_id", "created_at"}
    assert set(receipt) == root_keys
    assert set(replay) == root_keys
    assert receipt["success"] is replay["success"] is True
    assert receipt["entity_type"] == replay["entity_type"] == "expense"
    assert receipt["operation"] == replay["operation"] == "create"
    assert receipt["entity_id"] == replay["entity_id"] == ident
    assert receipt["data"] == replay["data"]
    data = receipt["data"]
    assert set(data) == data_keys and data["id"] == ident and data["account_id"] == 1
    assert data["request_id"] == request_id and type(data["amount"]) is float
    assert data["amount"] == 321.0 and data["description"] == description
    assert data["category"] == payload["category"] and data["functional_category"] == payload["functional_category"]
    assert data["expense_date"].startswith(payload["expense_date"])
    assert data["has_invoice"] is False and data["payment_method"] == "company" and data["payment_status"] == "unpaid"
    assert data["image_url"] == "" and isinstance(data["created_at"], str)
    assert receipt["summary"] and replay["summary"] and receipt["ai_hint"] and replay["ai_hint"]
    assert receipt["changes"] == {"payable": {"amount": "+321.00"}}
    assert replay["changes"] == {**receipt["changes"], "replayed": True}
    db.expire_all()
    original = db.get(models.Expense, ident)
    assert original.account_id == 1 and original.request_id == request_id and original.amount_l1 == Decimal("321.00")
    assert original.created_at.isoformat() == data["created_at"]
    assert original.expense_date_l1.isoformat() == data["expense_date"]
    assert db.query(models.Expense).filter_by(account_id=1, request_id=request_id).count() == 1
    assert db.query(AccountMove).filter_by(source_type="expense", source_id=ident).count() == 1
    clone = {**payload, "request_id": f"confirmed-{uuid.uuid4().hex}"}
    denied = client.post("/api/expenses", headers=H, json=clone)
    assert denied.status_code == 409 and denied.json()["error"]["data"]["expense_id"] == ident
    confirmed = client.post("/api/expenses", headers=H, json={**clone, "confirm_duplicate_expense_id": ident})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["entity_id"] != ident
    assert confirmed.json()["data"]["request_id"] == clone["request_id"]
    other = _new(client, "expense-named-foreign")
    foreign = _scoped(client, "POST", "/api/expenses", other, json=payload)
    assert foreign.status_code == 200, foreign.text
    assert foreign.json()["data"]["account_id"] == other["id"]
    assert foreign.json()["entity_id"] != ident and foreign.json()["data"]["request_id"] == request_id


def test_personal_named_post_actual_original_and_attachment_binding(client, db):
    book, other = _new_personal(client), _new_personal(client)
    payloads = (
        {"type": "expense", "amount": "88.00", "category": "餐饮", "description": "个人原件甲", "date": "2026-06-15"},
        {"type": "expense", "amount": "89.00", "category": "餐饮", "description": "个人原件乙", "date": "2026-06-16"},
    )
    before_moves = db.query(AccountMove).count()
    stage_response = _scoped(client, "POST", "/api/upload/image", book,
        data={"business_type": "personal", "record_id": "0"}, files={"file": ("个人原件.png", _PNG, "image/png")})
    assert stage_response.status_code == 200, stage_response.text
    stage = stage_response.json()
    receipts = []
    for payload in payloads:
        result = _scoped(client, "POST", "/api/personal", book, json=payload)
        assert result.status_code == 200, result.text
        body = result.json()
        receipts.append(body)
        keys = {"id", "type", "amount", "category", "description", "image_url", "date", "created_at"}
        assert set(body) == (keys if OLD_WIRE else keys | {"account_id"})
        if not OLD_WIRE:
            assert body["account_id"] == book["id"]
        assert type(body["id"]) is int and body["id"] > 0
        assert body["amount"] == payload["amount"] and body["type"] == payload["type"]
        assert body["category"] == payload["category"] and body["description"] == payload["description"]
        assert body["date"].startswith(payload["date"]) and body["image_url"] == ""
        assert isinstance(body["created_at"], str)
        db.expire_all()
        row = db.get(models.PersonalTransaction, body["id"])
        assert row.account_id == book["id"] and row.amount_l1 == Decimal(payload["amount"])
        assert row.description == payload["description"] and row.date_l1.isoformat() == body["date"]
        assert row.created_at.isoformat() == body["created_at"]
    assert receipts[0]["id"] != receipts[1]["id"]
    chosen, untouched = receipts[0]["id"], receipts[1]["id"]
    binding = stage["image_url"] + "/bind"
    data = {"business_type": "personal", "record_id": chosen}
    denied = _scoped(client, "POST", binding, other, json=data)
    assert denied.status_code == 404, denied.text
    db.expire_all()
    assert db.get(BusinessImageAttachment, stage["id"]).entity_id is None
    bound = _scoped(client, "POST", binding, book, json=data)
    assert bound.status_code == 200 and bound.json()["id"] == stage["id"], bound.text
    db.expire_all()
    attached = db.get(BusinessImageAttachment, stage["id"])
    assert attached.entity_id == chosen and attached.ledger_uid == book["ledger_uid"]
    other_record = _scoped(client, "GET", "/api/attachments/images", book,
                           params={"business_type": "personal", "record_id": untouched})
    assert other_record.status_code == 200 and other_record.json()["items"] == [], other_record.text
    assert db.query(AccountMove).count() == before_moves
