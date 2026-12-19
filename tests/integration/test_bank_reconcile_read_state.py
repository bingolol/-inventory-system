"""Exercise the browser's bank reconciliation GET with synthetic records only."""
from datetime import date
from decimal import Decimal

import models
from models_bank import BankReconciliation, BankStatement, ReconciliationItem
from tests.helpers import headers
from helpers import get_account_id, make_headers

URL = "/api/bank/reconciliation"


def _account(db, aid, number):
    row = models.BankAccount(account_id=aid, bank_name="虚构银行",
                             account_number=number, balance_l4=Decimal("0"))
    db.add(row)
    db.flush()
    return row.id


def _reconciliation(db, aid, bank, status, bank_amount):
    row = BankReconciliation(
        account_id=aid, bank_account_id=bank, period="2026-03", status=status,
        book_balance_l4=Decimal("988.88"), statement_balance_l1=bank_amount,
        adjusted_book_l4=Decimal("988.88"), adjusted_statement_l4=bank_amount,
    )
    db.add(row)
    db.flush()
    return row.id


def test_get_empty_imported_generated_and_confirmed_distinct(client, db):
    def read(period="2026-03", bank=None):
        query = {"period": period}
        if bank is not None:
            query["bank_account_id"] = bank
        response = client.get(URL, params=query, headers=headers())
        assert response.status_code == 200, response.text
        return response.json()

    assert read() == {"exists": False, "statement_imported": False, "statement_ids": []}
    aid = get_account_id()
    a = _account(db, aid, "TEST-A")
    b = _account(db, aid, "TEST-B")
    statement = BankStatement(account_id=aid, bank_account_id=a, period_start=date(2026, 3, 1),
                              period_end=date(2026, 3, 31), closing_balance_l1=Decimal("141.00"))
    db.add(statement)
    db.flush()
    source_id = statement.id
    db.commit()

    imported = read(bank=a)
    assert imported == {"exists": False, "statement_imported": True,
                        "statement_ids": [source_id], "bank_account_id": a}
    assert read(bank=b)["statement_ids"] == []
    assert not read("2026-04", bank=a)["statement_imported"]
    source = client.get(f"/api/bank/statement/{source_id}", headers=headers()).json()
    assert source["bank_account_id"] == a
    assert source["opening_balance"] is None and source["closing_balance"] == 141

    generated = _reconciliation(db, aid, a, "balanced", Decimal("141.00"))
    confirmed = _reconciliation(db, aid, b, "confirmed", Decimal("222.00"))
    db.add(ReconciliationItem(reconciliation_id=generated, item_type="bank_received_not_book",
                              amount_l2=Decimal("8.29"), direction="in"))
    db.commit()
    for bank, rec in ((a, generated), (b, confirmed), (a, generated)):
        current = read(bank=bank)
        assert set(current) == {
            "exists", "bank_account_id", "statement_imported", "statement_ids",
            "book_balance_scope", "id", "period", "status", "book_balance",
            "statement_balance", "adjusted_book", "adjusted_statement", "balanced", "items",
        }
        assert current["id"] == rec and current["exists"] is True
        assert current["bank_account_id"] == bank
        assert current["book_balance_scope"] == "ledger_bank_deposits"
        assert current["status"] == ("balanced" if bank == a else "confirmed")
        assert current["statement_balance"] == (141 if bank == a else 222)
        assert current["statement_imported"] is (bank == a)
        assert [item["amount"] for item in current["items"]] == ([8.29] if bank == a else [])
    assert read()["id"] == generated


def test_wrong_ledger_and_bad_period_are_not_empty_success(client, db):
    a = _account(db, get_account_id(), "TEST-A")
    db.commit()
    other = client.post("/api/accounts", headers=headers(), json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "name": "虚构账本", "code": "bank-read-scope-other", "type": "company",
    })
    assert other.status_code == 200, other.text
    db.commit()
    inaccessible = client.get(URL, params={"period": "2026-03", "bank_account_id": a},
                              headers=make_headers(account_id=other.json()["id"]))
    assert inaccessible.status_code >= 400
    assert inaccessible.json()["error"]["code"] == "BANK_ACCOUNT_NOT_FOUND"
    for period in ("2026-13", "0000-03"):
        malformed = client.get(URL, params={"period": period}, headers=headers())
        assert malformed.status_code == 422, malformed.text
        assert malformed.json()["error"]["code"] == "VALIDATION_ERROR"
