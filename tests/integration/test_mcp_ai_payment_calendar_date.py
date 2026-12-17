"""Exact calendar dates and safe replays for AI payment; HTTP keeps old behavior."""
from datetime import datetime, timezone

import pytest

import models
from helpers import get_entity_id, uniq
from tests.integration.test_cash_entry_parity import HEADERS
from tests.integration.test_mcp_ai_payment_funding import _invoke, _snapshot, scenario  # noqa: F401

_LEGACY_UNIX_SECONDS = int(datetime(2026, 9, 10, 12, tzinfo=timezone.utc).timestamp())


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("value", [20261215, "20261215", "1", 0, False, "2026-02-31"])
def test_ambiguous_and_non_calendar_values_cannot_create_payment(db, scenario, value, dry_run):
    facts, banks = scenario
    facts.update(payment_date=value, bank_account_id=banks[1])
    before = _snapshot(db, *banks)
    reply = _invoke(**facts, dry_run=dry_run)
    assert reply["error"]["code"] == "VALIDATION_ERROR"
    assert _snapshot(db, *banks) == before


@pytest.mark.parametrize(("date_value", "old_day"), [
    ("2026-09-10T16:05:00Z", "2026-09-10"),
    (_LEGACY_UNIX_SECONDS, "2026-09-10"),
])
def test_old_mcp_style_request_replays_original_http_date_without_rewriting(client, db, scenario, date_value, old_day):
    facts, banks = scenario
    facts.update(payment_date=date_value, bank_account_id=banks[1])
    # HTTP entry is unchanged. Confirm persisted legacy mapping, not just response wording.
    old = client.post("/api/payments", headers=HEADERS, json=facts)
    assert old.status_code == 200, old.text
    original = get_entity_id(old.json())
    assert db.get(models.Payment, original).payment_date_l1.date().isoformat() == old_day
    before = _snapshot(db, *banks)
    for dry_run in (True, False):
        reply = _invoke(**facts, dry_run=dry_run)
        assert f"原账记录的付款日期为 {old_day}" in reply["accounting_hint"]
        if dry_run:
            assert reply["status"] == "already_recorded" and reply["payment_id"] == original
            assert reply["payment_date"].startswith(old_day)
        else:
            assert reply["result"]["_idempotent"] and reply["result"]["entity_id"] == original
        assert _snapshot(db, *banks) == before


def test_beijing_calendar_date_is_preserved_from_preview_through_bank_and_receipt(db, scenario):
    facts, banks = scenario
    facts.update(payment_date="2026-09-10T16:05:00Z", bank_account_id=banks[1])
    local = "2026-09-11T00:05:00"
    before = _snapshot(db, *banks)
    preview = _invoke(**facts, dry_run=True)
    assert preview["payment_date"] == local and _snapshot(db, *banks) == before

    payment = _invoke(**facts)["result"]
    assert payment["data"]["payment_date"] == local
    flow = db.get(models.BankTransaction, payment["data"]["bank_transaction_id"])
    assert flow.transaction_date_l1.isoformat() == local
    after = _snapshot(db, *banks)
    replay = _invoke(**{**facts, "payment_date": local})
    assert replay["result"]["_idempotent"] and replay["result"]["entity_id"] == payment["entity_id"]
    assert _snapshot(db, *banks) == after


def test_ambiguity_between_current_and_historical_date_records_does_not_pick_a_payment(client, db, scenario):
    facts, banks = scenario
    facts.pop("idempotency_key")
    facts.update(bank_account_id=banks[1])
    ids = []
    for paid in ("2026-09-10", "2026-09-11"):
        response = client.post("/api/payments", headers=HEADERS, json={
            **facts, "payment_date": paid, "description": uniq("verified-two-days"),
        })
        assert response.status_code == 200, response.text
        ids.append(get_entity_id(response.json()))
    before = _snapshot(db, *banks)
    for dry_run in (True, False):
        result = _invoke(**{**facts, "payment_date": "2026-09-10T16:05:00Z", "dry_run": dry_run})
        assert result["error"]["code"] == "DUPLICATE_ENTRY"
        assert result["error"]["data"]["payment_ids"] == ids
    assert _snapshot(db, *banks) == before
