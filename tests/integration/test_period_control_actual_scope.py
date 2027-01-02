"""Synthetic real HTTP period control acceptance; no external filing or live book."""
from datetime import date

import pytest

from factories import api_create_bank_account
from finance_integration import get_existing_ledger_id
from helpers import get_account_id
from models_finance import AccountMove, AccountPeriod
from models_tax_evidence import HistoricalTaxEvidence
from services.accounting_periods import effective_close_moves
from tests.integration.test_month_end_shared_check_485 import (
    _clean_sale_receipt, _fingerprint, _h, _post_close, _preview,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _period(db, name):
    db.expire_all()
    return db.query(AccountPeriod).filter_by(
        ledger_id=get_existing_ledger_id(db, get_account_id()), name=name).one()


def _active(db, row, kind="period_close"):
    return effective_close_moves(db, row.ledger_id, date.fromisoformat(f"{row.name}-01"),
                                date(row.date_end.year + (row.date_end.month == 12),
                                     row.date_end.month % 12 + 1, 1), kind)


def _force_payload(review):
    assert review["can_force"] is True
    return {"period": review["period"], "force": True, "require_confirm": False,
            "reason": "合成用户核对原期间与全部实际结转后正式重算",
            "expected_period_id": review["account_period_id"],
            "expected_close_move_ids": review["original_move_ids"]}


def test_normal_close_replay_force_and_public_reopen_share_actual_originals(client, db):
    _clean_sale_receipt(client)
    initial = _post_close(client)
    assert initial.status_code == 200, initial.text
    assert initial.json()["closed_state"]["closed"] is True
    row = _period(db, "2026-06")
    identity = row.id
    assert row.state == "closed"
    (original,) = _active(db, row)
    original_id = original.id
    assert original.account_period_id == identity
    assert original.date_l1 == date(2026, 6, 30)

    from hashlib import sha256
    import json
    from commands.confirmation import confirmation_target_stamp
    from commands.month_end import MonthEndClose, ReopenPeriod
    from services.accounting_periods import prepare_reopen_targets

    def legacy_digest(include_monthly_exemption):
        ledger, actual_row, moves = prepare_reopen_targets(
            db, get_account_id(), "2026-06", include_monthly_exemption=include_monthly_exemption)
        actual = {"ledger_id": ledger.id, "period": "2026-06",
                  "period_id": actual_row.id, "period_state": actual_row.state,
                  "cost_closed": actual_row.cost_closed, "profit_closed": actual_row.profit_closed,
                  "source_vouchers": sorted((m.id, m.date_l1.isoformat(), m.source_type, m.source_id) for m in moves)}
        return sha256(json.dumps(actual, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    force_cmd = MonthEndClose(account_id=get_account_id(), operator="user", period="2026-06", force=True)
    reopen_cmd = ReopenPeriod(account_id=get_account_id(), operator="user", period="2026-06")
    original_force = confirmation_target_stamp(db, force_cmd)
    original_reopen = confirmation_target_stamp(db, reopen_cmd)
    assert original_force == legacy_digest(False)
    assert original_reopen == legacy_digest(True)

    before = _fingerprint(db)
    replay = _post_close(client)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["account_period_id"] == identity
    assert _fingerprint(db) == before

    force = _force_payload(_preview(client)["force_review"])
    assert original_id in force["expected_close_move_ids"]
    for bad in ({**force, "reason": ""}, {**force, "expected_close_move_ids": []}):
        rejected = client.post("/api/finance/month-close", headers=_h(), json=bad)
        assert rejected.status_code in (400, 409, 422), rejected.text
        assert _fingerprint(db) == before
        assert _period(db, "2026-06").state == "closed"

    closed = client.post("/api/finance/month-close", headers=_h(), json=force)
    assert closed.status_code == 200, closed.text
    assert closed.json()["account_period_id"] == identity
    row = _period(db, "2026-06")
    (replacement,) = _active(db, row)
    replacement_id = replacement.id
    assert confirmation_target_stamp(db, force_cmd) == legacy_digest(False) != original_force
    assert confirmation_target_stamp(db, reopen_cmd) == legacy_digest(True) != original_reopen
    assert replacement_id != original_id
    assert replacement.account_period_id == identity
    reversal = db.query(AccountMove).filter_by(reversed_entry_id=original_id,
        is_reversal=True, state="posted").one()
    assert reversal.account_period_id == identity
    assert reversal.date_l1 == date(2026, 6, 30)
    assert db.get(AccountMove, original_id).account_period_id == identity

    # An old force payload is no longer permission for another recalculation.
    after = _fingerprint(db)
    old = client.post("/api/finance/month-close", headers=_h(), json=force)
    assert old.status_code in (400, 409, 422), old.text
    assert _fingerprint(db) == after
    reopened = client.post("/api/finance/month-close/reopen", headers=_h(), json={
        "period": "2026-06", "reason": "合成正式反月结"})
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["account_period_id"] == identity
    assert _period(db, "2026-06").state == "open"
    reverse_new = db.query(AccountMove).filter_by(reversed_entry_id=replacement_id,
        is_reversal=True, state="posted").one()
    assert reverse_new.account_period_id == identity
    assert not _active(db, _period(db, "2026-06"))
    assert _preview(client)["closed_state"]["closed"] is False
    reclosed = _post_close(client)
    assert reclosed.status_code == 200, reclosed.text
    assert _period(db, "2026-06").state == "closed"
    (third,) = _active(db, _period(db, "2026-06"))
    assert third.id not in {original_id, replacement_id}
    assert third.account_period_id == identity


def test_december_close_and_year_close_are_same_actual_period_distinct_vouchers(client, db):
    bank_id, _ = api_create_bank_account(client, _h())
    entry = client.post("/api/bank/entry", headers=_h(), json={
        "entry_type": "interest_income", "amount": "100",
        "transaction_date": "2026-12-15", "bank_account_id": bank_id,
    })
    assert entry.status_code == 200, entry.text
    closed = _post_close(client, period="2026-12")
    assert closed.status_code == 200, closed.text
    row = _period(db, "2026-12")
    assert row.state == "closed"
    (profit,) = _active(db, row)
    (year,) = _active(db, row, "year_close")
    assert profit.id != year.id
    assert profit.account_period_id == year.account_period_id == row.id
    assert profit.date_l1 == year.date_l1 == date(2026, 12, 31)
    reviewed = _preview(client, "2026-12")["force_review"]
    assert set(reviewed["original_move_ids"]) == {profit.id, year.id}
    before = _fingerprint(db)
    repeated = _post_close(client, period="2026-12")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["idempotent_replay"] is True
    assert _fingerprint(db) == before


def test_historical_declaration_is_recordable_without_gl_but_blocks_automatic_force(client, db):
    _clean_sale_receipt(client)
    initial = _post_close(client)
    assert initial.status_code == 200, initial.text
    row = _period(db, "2026-06")
    identity = row.id
    proof_before = _force_payload(_preview(client)["force_review"])
    moves_before = {(m.id, m.source_type, m.source_id, m.account_period_id)
                    for m in db.query(AccountMove).all()}
    # This is a synthetic local historical evidence registration, not a tax-authority call.
    evidence = client.post("/api/historical-tax-evidence", headers=_h(), json={
        "record_type": "declaration", "tax_name": "增值税",
        "period_start": "2026-04-01", "period_end": "2026-06-30",
        "amount": "0", "reported_date": "2026-07-10",
        "source_key": "synthetic-period-control-external-original",
        "source_reference": "合成历史网上申报原件，仅本地留证",
        "verification_status": "verified",
    })
    assert evidence.status_code == 200, evidence.text
    db.expire_all()
    fact = db.query(HistoricalTaxEvidence).filter_by(
        source_key="synthetic-period-control-external-original").one()
    assert fact.amount == 0 and fact.reported_date == date(2026, 7, 10)
    assert {(m.id, m.source_type, m.source_id, m.account_period_id)
            for m in db.query(AccountMove).all()} == moves_before
    review = _preview(client)["force_review"]
    assert review["can_force"] is False and review["reason_code"] == "filed_history"
    assert review["account_period_id"] == identity
    before = _fingerprint(db)
    rejected = client.post("/api/finance/month-close", headers=_h(), json=proof_before)
    assert rejected.status_code in (409, 422), rejected.text
    assert _fingerprint(db) == before
    assert _period(db, "2026-06").state == "closed"
