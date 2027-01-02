"""Real, isolated period-control entry points; no external filing or live accounts."""

import pytest

from commands.confirmation import confirmation_target_stamp
from commands.month_end import ReopenPeriod
from factories import api_create_bank_account
from helpers import get_account_id
from models import OperationLog
from models_finance import AccountMove, AccountPeriod
from operation_result import EntityType
from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped
from tests.integration.test_month_end_shared_check_485 import _h, _post_close, _preview
from tests.integration.test_period_control_actual_scope import _active, _force_payload, _period

pytestmark = [pytest.mark.integration, pytest.mark.no_auto_confirm]


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    # Explicitly use real confirmation for the MCP case, not the test auto-approval.
    from commands import confirmation

    token = confirmation._auto_confirm.set(False)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


def _snapshot(db, *, pending=True):
    # Authentication/session maintenance is not a financial effect. Include all
    # business tables, voucher lines, balances, period state and audit records.
    db.rollback()
    omit = ("auth_audit_logs", "user_tokens")
    if not pending:
        omit += ("pending_command_confirms",)
    return _physical_snapshot(db.get_bind(), omit=omit)


def _interest(client, bank_id, day):
    response = client.post("/api/bank/entry", headers=_h(), json={
        "entry_type": "interest_income", "amount": "100",
        "transaction_date": day, "bank_account_id": bank_id,
    })
    assert response.status_code == 200, response.text


def _close(client, period):
    response = _post_close(client, period=period)
    assert response.status_code == 200, response.text
    assert response.json()["closed_state"]["closed"] is True
    return response.json()


def _reopen(client, period):
    return client.post("/api/finance/month-close/reopen", headers=_h(), json={
        "period": period, "reason": "合成管理员核对正式依赖，按期间顺序反结",
    })


def _blocked(client, db, earlier, later, old_force, expected_refs):
    before = _snapshot(db)
    review = _preview(client, earlier)["force_review"]
    assert review["can_force"] is False
    assert review["reason_code"] == "PERIOD_REOPEN_DEPENDENCY"
    assert review["later_closed_dependencies"]
    assert {item["period"] for item in review["later_closed_dependencies"]} == {later}
    actual_refs = {(item["kind"], item["account_period_id"] if item["kind"] == "period_state"
                    else item["voucher_id"]) for item in review["later_closed_dependencies"]}
    assert actual_refs == expected_refs
    assert _snapshot(db) == before

    # The originally complete force payload cannot authorize an early write
    # after a real subsequent month has become closed. Both real HTTP entries
    # report the same dependency rather than failing unrelated input validation.
    public = _reopen(client, earlier)
    assert public.status_code == 409, public.text
    error = public.json()["error"]
    assert error["code"] == "PERIOD_REOPEN_DEPENDENCY", public.text
    assert later in error["data"]["details"]
    assert error["data"]["later_closed_dependencies"] == review["later_closed_dependencies"]
    assert _snapshot(db) == before
    # Input remains the exact actual same original period and voucher set.
    assert review["account_period_id"] == old_force["expected_period_id"]
    assert sorted(review["original_move_ids"]) == sorted(old_force["expected_close_move_ids"])
    force = client.post("/api/finance/month-close", headers=_h(), json=old_force)
    assert force.status_code == 409, force.text
    error = force.json()["error"]
    assert error["code"] == "PERIOD_REOPEN_DEPENDENCY", force.text
    assert later in error["data"]["details"]
    assert error["data"]["force_review"]["later_closed_dependencies"] == review["later_closed_dependencies"]
    assert _snapshot(db) == before

    # Previously completed ordinary close is a read-only replay, not a reopen.
    replay = _post_close(client, period=earlier)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert _snapshot(db) == before


@pytest.mark.parametrize("earlier,later,has_profit", [
    ("2026-06", "2026-07", False),  # A genuine empty closed month has no vouchers.
    ("2026-06", "2026-07", True),
    ("2026-06", "2026-12", True),  # Actual profit and year-transfer vouchers.
    ("2025-12", "2026-01", True),  # The next accounting year is still dependent.
])
def test_closed_later_period_blocks_both_entries_until_explicit_reverse_order(client, db, earlier, later, has_profit):
    bank_id, _ = api_create_bank_account(client, _h())
    _interest(client, bank_id, f"{earlier}-15")
    _close(client, earlier)
    first = _period(db, earlier)
    first_id = first.id
    first_originals = {move.id for kind in (EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value)
                       for move in _active(db, first, kind)}
    assert first_originals
    old_force = _force_payload(_preview(client, earlier)["force_review"])
    if has_profit:
        _interest(client, bank_id, f"{later}-15")
    _close(client, later)
    last = _period(db, later)
    last_id = last.id
    later_profit = {m.id for m in _active(db, last)}
    later_year = {m.id for m in _active(db, last, EntityType.YEAR_CLOSE.value)}
    assert bool(later_profit) is has_profit
    assert bool(later_year) is (later.endswith("-12") and has_profit)
    later_originals = later_profit | later_year
    dependencies = {("period_state", last_id)} | {("voucher", ident) for ident in later_originals}
    _blocked(client, db, earlier, later, old_force, dependencies)
    assert _period(db, earlier).state == "closed"
    assert _period(db, later).state == "closed"

    valid = _reopen(client, later)
    assert valid.status_code == 200, valid.text
    assert valid.json()["account_period_id"] == last_id
    assert {item["original_id"] for item in valid.json()["reversed_vouchers"]} == later_originals
    last = _period(db, later)
    assert last.state == "open" and not last.cost_closed and not last.profit_closed
    assert not _active(db, last) and not _active(db, last, EntityType.YEAR_CLOSE.value)
    assert _preview(client, earlier)["force_review"]["can_force"] is True

    # The approved administrator can now reopen the original earlier period.
    opened = _reopen(client, earlier)
    assert opened.status_code == 200, opened.text
    assert opened.json()["account_period_id"] == first_id
    assert {item["original_id"] for item in opened.json()["reversed_vouchers"]} == first_originals
    db.expire_all()
    for ident in first_originals | later_originals:
        original = db.get(AccountMove, ident)
        reversal = db.query(AccountMove).filter_by(reversed_entry_id=ident, is_reversal=True, state="posted").one()
        assert original.state == "posted" and not original.is_reversal
        assert reversal.ledger_id == original.ledger_id
        assert reversal.account_period_id == original.account_period_id
        assert reversal.date_l1 == original.date_l1

    # Latest/open reverse sequence permits proper chronological re-close.
    _close(client, earlier)
    _close(client, later)
    assert _period(db, earlier).state == _period(db, later).state == "closed"


def test_legacy_effective_year_close_without_period_rows_blocks_but_read_replay_survives(client, db):
    bank_id, _ = api_create_bank_account(client, _h())
    _interest(client, bank_id, "2026-06-15")
    _close(client, "2026-06")
    first = _period(db, "2026-06")
    _interest(client, bank_id, "2026-12-15")
    _close(client, "2026-12")
    last = _period(db, "2026-12")
    (year,) = _active(db, last, EntityType.YEAR_CLOSE.value)
    later_ids = {move.id for kind in (EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value)
                 for move in _active(db, last, kind)}
    assert year.id in later_ids
    first_original_ids = [move.id for move in _active(db, first)]
    assert first_original_ids

    # Explicit historical fixture: this separate copy predates the period-row
    # identity link. Preserve actual vouchers and every amount, not a fabricated
    # close marker. This is not a live write or a deletion in the source DB.
    ledger_id = first.ledger_id
    moves = db.query(AccountMove).filter(AccountMove.account_period_id.in_((first.id, last.id))).all()
    db.load_history((first, None), (last, None),
                    *((move, {"account_period_id": None}) for move in moves))
    assert db.query(AccountPeriod).filter_by(ledger_id=ledger_id).count() == 0
    old_force = {"period": "2026-06", "force": True, "require_confirm": False,
                 "reason": "合成原始历史结转重做", "expected_period_id": None,
                 "expected_close_move_ids": first_original_ids}
    _blocked(client, db, "2026-06", "2026-12", old_force,
             {("voucher", identity) for identity in later_ids})


def test_other_ledger_closure_and_filing_do_not_block_selected_book(client, db):
    _close(client, "2026-06")
    first_id = _period(db, "2026-06").id
    other = _new(client, "period-dependency-other")
    closed = _scoped(client, "POST", "/api/finance/month-close", other,
                     json={"period": "2026-07", "require_confirm": False})
    assert closed.status_code == 200, closed.text
    other_id = closed.json()["account_period_id"]
    assert other_id != first_id
    from models_tax_evidence import HistoricalTaxEvidence
    _history_tax(client, "other-ledger-later-declaration", book=other)
    db.expire_all()
    evidence = db.query(HistoricalTaxEvidence).filter_by(source_key="other-ledger-later-declaration").one()
    assert evidence.account_id == other["id"]
    review = _preview(client)["force_review"]
    assert review["can_force"] is True
    assert review["later_closed_dependencies"] == [] and review["later_declaration_evidence"] == []
    opened = _reopen(client, "2026-06")
    assert opened.status_code == 200, opened.text
    assert opened.json()["account_period_id"] == first_id
    assert _period(db, "2026-06").state == "open"
    assert db.get(AccountPeriod, other_id).state == "closed"


def _history_tax(client, key, *, book=None):
    body = {
        "record_type": "declaration", "tax_name": "增值税",
        "period_start": "2026-07-01", "period_end": "2026-07-31", "amount": "0",
        "reported_date": "2026-08-15", "source_key": key,
        "source_reference": "合成当地原申报证据，仅本地登记", "verification_status": "verified",
    }
    response = (_scoped(client, "POST", "/api/historical-tax-evidence", book, json=body)
                if book is not None else client.post("/api/historical-tax-evidence", headers=_h(), json=body))
    assert response.status_code == 200, response.text


def test_later_filing_without_closed_dependency_is_disclosed_and_preserved(client, db):
    from models_finance import VATDeclaration, IncomeTaxDeclaration, SurchargeDeclaration
    from models_tax_evidence import HistoricalTaxEvidence
    from tests.integration.test_tax_declaration_revision_sources import _vat
    from tests.integration.test_tax_payment_registration import _seed_income_tax_declaration

    bank_id, _ = api_create_bank_account(client, _h())
    _interest(client, bank_id, "2026-06-15")
    _close(client, "2026-06")
    old_force = _force_payload(_preview(client)["force_review"])
    cmd = ReopenPeriod(account_id=get_account_id(), operator="user", period="2026-06", reason="合成核实")
    old_stamp = confirmation_target_stamp(db, cmd)
    # These are local records of synthetic filing evidence only; there is no
    # call to a tax authority, and no later month is closed in this example.
    _history_tax(client, "synthetic-later-evidence")
    vat = _vat(client, "2026-Q3", "0", "合成后期VAT回执", "2026-10-15")
    assert vat.status_code == 200, vat.text
    vat_id = vat.json()["data"]["id"]
    cit_id = _seed_income_tax_declaration(client, db, "2026-Q3", "0", declared_date="2026-10-15")["declaration_id"]
    sur = client.post("/api/tax/surcharge-declaration", headers=_h(), json={
        "period": "2026-Q3", "urban_construction_tax_l1": "0", "education_surcharge_l1": "0",
        "local_education_surcharge_l1": "0", "declared_at": "2026-10-15",
        "source_evidence": "合成后期附加税回执", "vat_declaration_id": vat_id,
    })
    assert sur.status_code == 200, sur.text
    surcharge_id = sur.json()["data"]["id"]
    db.expire_all()
    historical_id = db.query(HistoricalTaxEvidence.id).filter_by(source_key="synthetic-later-evidence").scalar()
    expected = {(VATDeclaration.__tablename__, vat_id), (IncomeTaxDeclaration.__tablename__, cit_id),
                (SurchargeDeclaration.__tablename__, surcharge_id), (HistoricalTaxEvidence.__tablename__, historical_id)}
    before = _snapshot(db)
    review = _preview(client)["force_review"]
    assert not review["can_force"] and review["reason_code"] == "later_filed_history"
    assert review["later_closed_dependencies"] == []
    refs = review["later_declaration_evidence"]
    assert {(item["source"], item["id"]) for item in refs} == expected
    assert confirmation_target_stamp(db, cmd) != old_stamp
    force = client.post("/api/finance/month-close", headers=_h(), json=old_force)
    assert force.status_code == 422, force.text
    assert force.json()["error"]["data"]["force_review"]["reason_code"] == "later_filed_history"
    assert _snapshot(db) == before

    # A formal user-initiated reopen stays legal. Its actual receipt and audit
    # expose the later evidence to be reconciled; no filing version is rewritten.
    opened = _reopen(client, "2026-06")
    assert opened.status_code == 200, opened.text
    assert opened.json()["later_declaration_evidence"] == refs
    assert _period(db, "2026-06").state == "open"
    log = db.query(OperationLog).filter_by(account_id=get_account_id(), entity_type="accounting_period",
        entity_id=opened.json()["account_period_id"], operation="reopen").one()
    assert log.business_source["later_declaration_evidence"] == refs
    after = _snapshot(db)
    tax_tables = {source for source, _identity in expected} | {"tax_payment_registrations", "payments"}
    assert {table: rows for table, rows in before if table in tax_tables} == {
        table: rows for table, rows in after if table in tax_tables}


def test_approved_mcp_force_rechecks_newer_closure_before_any_effect(client, db, monkeypatch):
    import os
    from mcp_server import tools
    from tests.integration.test_ledger_identity import _mcp_auth, _sdk
    from tests.integration.test_mcp_protocol_layer import _select_book

    _close(client, "2026-06")
    payload = _force_payload(_preview(client)["force_review"])
    _mcp_auth(db, monkeypatch)
    book = _select_book(tools, get_account_id())
    before_card = _snapshot(db, pending=False)
    is_error, pending = _sdk("month_end_close", payload)
    assert not is_error and pending["status"] == "pending_confirmation", pending
    assert _snapshot(db, pending=False) == before_card
    token = pending["confirm_token"]
    approved = client.post(f"/api/confirm/{token}", headers={
        **_h(), "Authorization": "Bearer " + os.environ["INVENTORY_MCP_ACCESS_TOKEN"],
        "X-Ledger-UID": book["ledger_uid"],
    })
    assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
    assert _snapshot(db, pending=False) == before_card

    _close(client, "2026-07")
    before = _snapshot(db)
    is_error, rejected = _sdk("month_end_close", {**payload, "confirm_token": token})
    assert is_error and rejected["error"]["code"] == "PERIOD_REOPEN_DEPENDENCY", rejected
    assert _snapshot(db) == before
    assert _period(db, "2026-06").state == _period(db, "2026-07").state == "closed"
