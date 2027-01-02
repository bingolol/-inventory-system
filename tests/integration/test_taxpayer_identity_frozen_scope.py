"""Actual HTTP and assistant tool parity for sealed taxpayer identity history (synthetic)."""
from datetime import date

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, headers
from models_finance import VATDeclaration
from services.taxpayer_history import resolve_identity_record
from test_support.auth import test_auth_headers as authenticated_test_headers
from tests.integration.test_switch_taxpayer_command import _declare_vat

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


@pytest.fixture
def mcp(db, monkeypatch):
    from mcp_server import account_context, tools

    auth = authenticated_test_headers(account_id=get_account_id(), db=db)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    book = next(row for row in context["accounts"] if row["id"] == get_account_id())
    selected = tools.set_current_account({"account_id": book["id"], "ledger_uid": book["ledger_uid"],
                                          "instance_id": context["identity"]["instance_id"]})
    assert selected["current_account"]["ledger_uid"] == book["ledger_uid"]
    return tools


def _snapshot(db):
    db.expire_all()
    aid = get_account_id()
    account = db.get(models.Account, aid)
    facts = [(x.id, x.effective_date, x.taxpayer_type_l3, x.confirmation_status, x.basis, x.superseded_by_id)
             for x in db.query(models.TaxpayerTypeHistory).filter_by(account_id=aid).order_by(models.TaxpayerTypeHistory.id)]
    declarations = [(r.id, r.period, r.period_start, r.period_end, r.taxpayer_type, r.vat_payable_l1, r.declared_vat_l1)
                    for r in db.query(VATDeclaration).filter_by(account_id=aid).order_by(VATDeclaration.id)]
    return (account.name, account.taxpayer_type_l3, facts, declarations)


def _change(client, kind, day):
    return client.put(f"/api/accounts/{get_account_id()}", headers=headers(), json={
        "name": "虚构身份核验", "taxpayer_type": kind, "effective_date": day, "basis": "合成身份通知书"})


def _correct(client, record_id, kind, day):
    return client.post(f"/api/accounts/{get_account_id()}/taxpayer-identities/{record_id}/correction",
                       headers=headers(), json={"taxpayer_type": kind, "effective_date": day,
                                              "basis": "合成更正通知书"})


def test_declared_scope_http_and_mcp_switch_reject_identically(client, db, mcp):
    _declare_vat(client, "2026-Q3")  # synthetic local snapshot, never an external filing
    before = _snapshot(db)
    with pytest.raises(BusinessError) as exc:
        mcp.TOOL_HANDLERS['switch_taxpayer_type']({"taxpayer_type": "general", "effective_date": "2026-08-15", "basis": "合成主管机关身份通知"})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.data["latest_declared_period_end"] == "2026-09-30"
    assert _snapshot(db) == before
    result = _change(client, "general", "2026-08-15")
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _snapshot(db) == before
    # The next effective month is legitimate (not a date later than today).
    later = _change(client, "general", "2026-10-01")
    assert later.status_code == 200, later.text
    after = _snapshot(db)
    assert after[3] == before[3]
    assert len(after[2]) == len(before[2]) + 1
    account = db.get(models.Account, get_account_id())
    assert resolve_identity_record(db, account, date(2026, 9, 30))["taxpayer_type_l3"] == "small_scale"
    assert resolve_identity_record(db, account, date(2026, 10, 1))["taxpayer_type_l3"] == "general"


@pytest.mark.parametrize("direction", ["into_declared", "out_of_declared"])
def test_correction_cannot_move_into_or_out_of_declared_scope(client, db, direction):
    _declare_vat(client, "2026-Q3")
    later = _change(client, "general", "2026-10-01")
    assert later.status_code == 200, later.text
    before = _snapshot(db)
    old_id, later_id = before[2][0][0], before[2][-1][0]
    record_id, kind, day = ((later_id, "general", "2026-08-01") if direction == "into_declared"
                            else (old_id, "small_scale", "2026-10-02"))
    response = _correct(client, record_id, kind, day)
    assert response.status_code == 422, response.text
    assert _snapshot(db) == before


def test_correction_cannot_overwrite_another_effective_day(client, db):
    assert _change(client, "general", "2026-06-01").status_code == 200
    assert _change(client, "small_scale", "2026-07-01").status_code == 200
    before = _snapshot(db)
    previous = next(r[0] for r in before[2] if r[1] == date(2026, 6, 1))
    response = _correct(client, previous, "general", "2026-07-01")
    assert response.status_code == 409, response.text
    assert _snapshot(db) == before


def test_old_conflicting_effective_records_are_not_resolved_by_max_id(client, db):
    assert _change(client, "general", "2026-06-01").status_code == 200
    db.add(models.TaxpayerTypeHistory(account_id=get_account_id(), taxpayer_type_l3="small_scale",
        effective_period="2026-06", effective_date=date(2026, 6, 1), basis="合成历史冲突",
        confirmation_status="confirmed", is_initial=False))
    db.commit()
    account = db.get(models.Account, get_account_id())
    assert resolve_identity_record(db, account, date(2026, 5, 31))["taxpayer_type_l3"] == "small_scale"
    with pytest.raises(BusinessError) as exc:
        resolve_identity_record(db, account, date(2026, 6, 1))
    assert exc.value.code == ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
    assert exc.value.data["reason"] == "conflicting_effective_date"
    assert len(_snapshot(db)[2]) == 3


def test_actual_closed_month_cannot_have_identity_changed_without_declared_snapshot(client, db):
    bank = client.post("/api/bank-accounts", headers=headers(), json={
        "bank_name": "虚构身份期初银行", "account_number": "F5-IDENTITY-BANK", "balance": 0})
    assert bank.status_code == 200, bank.text
    body = dict.fromkeys(("cash_balance", "accounts_receivable", "inventory_value", "fixed_assets_original",
                          "accumulated_depreciation", "intangible_assets_original", "accumulated_amortization",
                          "accounts_payable", "tax_payable", "long_term_borrowings", "retained_earnings"), 0)
    body.update(date="2026-06-01", bank_balance="100", paid_in_capital="100", force=False)
    opening = client.post("/api/opening-balances", headers=headers(), json=body)
    assert opening.status_code == 200, opening.text
    result = client.post("/api/finance/month-close", headers=headers(), json={"period": "2026-06", "require_confirm": True})
    assert result.status_code == 200, result.text
    before = _snapshot(db)
    assert before[3] == []
    bad = _change(client, "general", "2026-06-15")
    assert bad.status_code == 409, bad.text
    assert bad.json()["error"]["code"] == "PERIOD_CLOSED"
    assert _snapshot(db) == before
    good = _change(client, "general", "2026-07-01")
    assert good.status_code == 200, good.text


def test_mcp_does_not_fabricate_identity_evidence_when_user_supply_is_missing(client, db, mcp):
    before = _snapshot(db)
    with pytest.raises(BusinessError) as exc:
        mcp.TOOL_HANDLERS['switch_taxpayer_type']({"taxpayer_type": "general", "effective_date": "2026-06-17"})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.data["field"] == "basis"
    assert _snapshot(db) == before
    result = mcp.TOOL_HANDLERS['switch_taxpayer_type']({"taxpayer_type": "general", "effective_date": "2026-06-17",
                                                          "basis": "合成主管机关通知书标识SYNTH-2026"})
    assert result["ok"] is True, result
    assert _snapshot(db)[2][-1][4] == "合成主管机关通知书标识SYNTH-2026"
