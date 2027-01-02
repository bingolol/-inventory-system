"""Actual posting must respect exact historical accounting-period evidence."""
from datetime import date

import pytest

import models
from factories import api_create_bank_account
from helpers import headers
from models_finance import AccountMove, AccountPeriod
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_period_lock_464 import _close

pytestmark = pytest.mark.integration


def test_historical_overlapping_closed_period_cannot_admit_new_posting(client, db, fresh_tables):
    bank, _ = api_create_bank_account(client, headers())
    _close(client, "2026-06")
    reopened = client.post("/api/finance/month-close/reopen", headers=headers(), json={
        "period": "2026-06", "reason": "合成真实空月重开",
    })
    assert reopened.status_code == 200, reopened.text
    _close(client, "2026-07")
    db.expire_all()
    earlier = db.query(AccountPeriod).filter_by(name="2026-06").one()
    later = db.query(AccountPeriod).filter_by(name="2026-07", ledger_id=earlier.ledger_id).one()
    assert (earlier.state, later.state) == ("open", "closed")
    assert db.query(AccountMove).filter_by(ledger_id=earlier.ledger_id, source_type="period_close").count() == 0
    assert db.get(models.BankAccount, bank).balance_l4 == 0
    # An imported legacy copy contains two overlapping controls, one genuinely
    # closed. Build it with the approved fixture; original valid DB untouched,
    # real SQL/ORM guards installed before attempting a new user booking.
    original_period_id = earlier.id
    old_closed_id = later.id
    db.load_history((later, {"date_start": date(2026, 6, 1)}))
    assert db.get(AccountPeriod, original_period_id).state == "open"
    assert db.get(AccountPeriod, old_closed_id).state == "closed"
    # The historical fixture switches to a new database; establish the real
    # test-client login there before measuring business-side effects.
    authenticated = client.get("/api/accounts", headers=headers())
    assert authenticated.status_code == 200, authenticated.text
    before = _physical_snapshot(db.get_bind())
    response = client.post("/api/bank/entry", headers=headers(), json={
        "entry_type": "interest_income", "amount": "12.00",
        "bank_account_id": bank, "transaction_date": "2026-06-15",
    })
    db.expire_all()
    observed = (response.status_code, response.text,
                str(db.get(models.BankAccount, bank).balance_l4), db.query(AccountMove).count())
    assert response.status_code == 409, observed
    assert response.json()["error"]["code"] == "DATA_INTEGRITY_ERROR", observed
    assert _physical_snapshot(db.get_bind()) == before
