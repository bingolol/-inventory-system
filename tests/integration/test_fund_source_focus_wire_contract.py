"""Actual receipt/payment type identity under numeric ID collision."""
from decimal import Decimal
import uuid

import pytest

from helpers import get_entity_id, make_headers
from models import BankAccount, BankTransaction, Payment, Receipt
from models_finance import AccountMove
from test_support.reconciliation_fixtures import _h
from tests.integration.test_cash_idempotency import _payment_payload
from tests.integration.test_cash_serialization import _setup, _receipt_payload


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def test_fund_source_focus_same_number_distinct_wire_and_ledger(db, client):
    bank, purchase = _setup(client)
    payment_payload = {**_payment_payload(purchase, "43.00", bank, key="focus-pay"),
                       "payment_date": "2026-06-12T00:00:00", "description": "真实付款原单"}
    original_payment = client.post("/api/payments", headers=_h(), json=payment_payload)
    assert original_payment.status_code == 200, original_payment.text
    receipt_payload = {**_receipt_payload(client, bank), "amount": "51.00", "description": "真实收款原单"}
    original_receipt = client.post("/api/receipts", headers=_h(), json=receipt_payload)
    assert original_receipt.status_code == 200, original_receipt.text
    payment_id, receipt_id = get_entity_id(original_payment.json()), get_entity_id(original_receipt.json())
    assert payment_id == receipt_id == 1, "必须是真实独立资金表的同号冲突"

    def facts():
        db.expire_all()
        return (db.query(Payment).count(), db.query(Receipt).count(),
                db.query(BankTransaction).count(), db.query(AccountMove).count(),
                db.get(BankAccount, bank).balance_l4)

    before = facts()
    assert before[:2] == (1, 1)
    paid = client.get(f"/api/payments/{payment_id}", headers=_h())
    received = client.get(f"/api/receipts/{receipt_id}", headers=_h())
    assert paid.status_code == received.status_code == 200, (paid.text, received.text)
    p, r = paid.json(), received.json()
    assert p["id"] == r["id"] == 1
    assert p["account_id"] == r["account_id"] == 1
    assert p["payment_date"].startswith("2026-06-12") and "receipt_date" not in p
    assert r["receipt_date"].startswith("2026-06-20") and "payment_date" not in r
    assert Decimal(str(p["amount"])) == Decimal("43.00") == db.get(Payment, payment_id).amount_l1
    assert Decimal(str(r["amount"])) == Decimal("51.00") == db.get(Receipt, receipt_id).amount_l1
    assert p["description"] == "真实付款原单"
    assert r["description"] == "真实收款原单"
    assert p["payment_type"] == "purchase"
    assert r["receipt_type"] == "sale"
    assert facts() == before

    other = client.post("/api/accounts", headers=_h(), json={
        "name": "资金原单隔离测试", "code": f"FOCUS-{uuid.uuid4().hex[:8]}", "type": "company",
        "taxpayer_type": "general", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    foreign = make_headers(account_id=other.json()["id"])
    before_foreign = facts()
    for path in (f"/api/payments/{payment_id}", f"/api/receipts/{receipt_id}"):
        rejected = client.get(path, headers=foreign)
        assert rejected.status_code == 404, rejected.text
        assert "真实付款原单" not in rejected.text and "真实收款原单" not in rejected.text
    assert facts() == before_foreign
