"""Historical corrupt bank facts must not be hidden by pagination."""

import logging
from decimal import Decimal
import pytest
from database import Base
from models import BankTransaction
from tests.integration.test_bank_balance_history import _bank, _statement, _tx

logger = logging.getLogger(__name__)


def _snapshot(engine):
    with engine.connect() as db:
        return {t.name: db.execute(t.select().order_by(*t.primary_key.columns)).all()
                for t in Base.metadata.tables.values()}


@pytest.mark.parametrize("bad", [
    {"transaction_type": "unknown"},
    {"amount_l1": Decimal("-10.00")},
    {"amount_l1": Decimal("0.00")},
])
def test_invalid_history_cannot_produce_verified_first_page(client, db, bad):
    client.headers["X-Account-ID"] = "1"
    bank = _bank(client)
    assert _statement(client, bank, opening="0", start="2026-06-01", end="2026-06-01").status_code == 200
    first = _tx(client, bank, "inflow", "10.00", "2026-06-10")
    later = _tx(client, bank, "inflow", "20.00", "2026-06-11")
    q = {"bank_account_id": bank, "page_size": 1}
    valid = client.get("/api/bank-transactions", params=q)
    assert valid.status_code == 200, valid.text
    assert valid.json()["items"][0]["id"] == later["id"]
    assert Decimal(str(valid.json()["summary"]["inflow_total"])) == Decimal(30)
    assert Decimal(str(valid.json()["items"][0]["balance_after"])) == Decimal(30)
    other_bank = _bank(client)
    _tx(client, other_bank, "inflow", "7.00", "2026-06-12")
    source = db.get_bind()
    row = db.get(BankTransaction, first["id"])
    before = _snapshot(source)
    db.load_history((row, bad))
    assert _snapshot(source) == before
    # Establish the actual authenticated read in the copy before measuring no writes.
    other_query = {"bank_account_id": other_bank, "page_size": 1}
    other = client.get("/api/bank-transactions", params=other_query)
    assert other.status_code == 200, other.text
    assert Decimal(str(other.json()["summary"]["inflow_total"])) == Decimal(7)
    copied_before = _snapshot(db.get_bind())
    result = client.get("/api/bank-transactions", params=q)
    logger.info('BANK_OLD_EVIDENCE %r', (bad, result.status_code, result.text))
    assert _snapshot(source) == before
    assert result.status_code == 409, result.text
    assert result.json()["error"]["code"] == "DATA_INTEGRITY_ERROR"
    assert "summary" not in result.json()
    assert _snapshot(db.get_bind()) == copied_before
