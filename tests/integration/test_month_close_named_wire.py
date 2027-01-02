"""Exact real HTTP preview, confirm/retry and replay consumed by month-close frontend."""
from decimal import Decimal

from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from factories import api_create_bank_account, api_create_supplier
from helpers import get_entity_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.general_ledger_identity import get_existing_ledger_id
from tests.integration.test_ledger_identity import (
    _headers,
    _new,
    _physical_snapshot,
    _scoped,
)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _preview(client, book, period):
    return _ok(_scoped(client, "GET", "/api/finance/month-close/preview", book, params={"period": period}))


def _receipt(result, period):
    assert result["status"] == "ok" and result["period"] == period
    assert result["closed_state"]["period"] == period and result["closed_state"]["closed"] is True
    assert isinstance(result["closed_state"]["label"], str)
    assert result["period_close"]["period"] == period
    assert isinstance(result["period_close"]["status"], str)
    assert type(result["account_period_id"]) is int and result["account_period_id"] > 0
    assert type(result["depreciation_count"]) is int and result["depreciation_count"] >= 0
    for key in ("curr_vat", "target_income_tax"):
        assert key in result and (result[key] is None or type(result[key]) in (int, float))
    assert result["income_tax_unconfirmed"] is None or type(result["income_tax_unconfirmed"]) is bool
    assert result["income_tax_note"] is None or isinstance(result["income_tax_note"], str)


def _project_balances(db, account_id):
    ledger = get_existing_ledger_id(db, account_id)
    lines = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id).filter(
        AccountMove.ledger_id == ledger, LedgerAccount.ledger_id == ledger, AccountMove.state == "posted",
        LedgerAccount.code.in_((PRODUCTION_COST, MAIN_BUSINESS_COST))).all()
    return {key: sum((debit - credit for code, debit, credit in lines if code == key), Decimal(0))
            for key in (PRODUCTION_COST, MAIN_BUSINESS_COST)}


def test_named_month_close_preview_confirm_replay_actual_original_scope(client, db, fresh_tables):
    a = _new(client, "合成月结确认甲账")
    b = _new(client, "合成月结确认乙账")
    supplier_id, _ = api_create_supplier(client, _headers(a), name="合成真实外包供应商")
    bank_id, _ = api_create_bank_account(client, _headers(a))
    project_id = get_entity_id(_ok(_scoped(client, "POST", "/api/projects", a, json={
        "name": "合成当月未结转项目", "status": "active",
    })))
    for index, amount in enumerate(("587", "1500")):
        _ok(_scoped(client, "POST", "/api/projects/cost-entries", a, json={
            "project_id": project_id, "entry_type": "outsource_services", "amount": amount,
            "entry_date": "2026-06-10", "channel": "payable", "withholding_tax_amount": "0",
            "partner_id": supplier_id, "partner_type": "supplier", "notes": "合成实际独立外包服务",
            "idempotency_key": f"named-month-project-{index}",
        }))
    period = "2026-06"
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    preview = _preview(client, a, period)
    assert preview["period"] == period and preview["account_id"] == a["id"] and preview["readonly"] is True
    assert preview["can_close"] is False
    assert [row["code"] for row in preview["blockers"]] == ["MONTH_END_CONFIRM_REQUIRED"]
    assert isinstance(preview["blockers"][0]["message"], str)
    state = preview["closed_state"]
    assert state["period"] == period and state["closed"] is False
    assert isinstance(state["label"], str) and isinstance(state["note"], str)
    assert preview["force_review"]["period"] == period and preview["force_review"]["can_force"] is False
    assert isinstance(preview["qualification"]["note"], str)
    project = preview["unclosed_projects"]
    assert project["total_unclosed"] == 2087 and project["production_cost_balance"] == 2087
    rows = project["items"]
    assert rows == [{"project_id": project_id, "project_name": "合成当月未结转项目",
                     "entry_count": 2, "unclosed_amount": 2087.0}]
    bank = preview["bank_reconciliation"]
    assert bank["state"] == "not_started" and bank["all_confirmed"] is False and bank["blocking"] is False
    bank_row, = bank["items"]
    assert bank_row["bank_account_id"] == bank_id and bank_row["confirmed"] is False
    assert bank_row["state"] == "not_started" and isinstance(bank_row["bank_name"], str)
    assert isinstance(bank_row["account_number"], str) and isinstance(bank["note"], str)
    pending = preview["pending_items"]
    assert pending["total"] == len(pending["items"])
    assert any(item["amount"] == 2087 for item in pending["items"])
    for item in pending["items"]:
        assert all(isinstance(item[key], str) for key in ("source_type", "subject", "impact", "route"))
        assert "amount" in item and (item["amount"] is None or type(item["amount"]) in (int, float))
    assert isinstance(pending["amount_unknown_count"], int) and isinstance(pending["note"], str)
    assert all(isinstance(gap, str) for gap in pending["coverage_gaps"])
    summary = preview["reconciliation"]
    assert summary["period"] == period and summary["read_only"] is True
    assert {row["key"] for row in summary["checks"]} == {
        "balance_sheet_equation", "business_reconciliation", "bank_reconciliation", "month_end"}
    other = _preview(client, b, period)
    assert other["account_id"] == b["id"] and other["unclosed_projects"] is None
    assert other["pending_items"]["total"] == 0
    assert other["closed_state"]["period"] == period and other["closed_state"]["closed"] is False
    mismatch = _scoped(client, "GET", "/api/finance/month-close/preview",
                       {**a, "ledger_uid": b["ledger_uid"]}, params={"period": period})
    assert mismatch.status_code == 409 and mismatch.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    require = _scoped(client, "POST", "/api/finance/month-close", a,
                      json={"period": period, "require_confirm": True})
    assert require.status_code == 409, require.text
    error = require.json()["error"]
    assert error["code"] == "MONTH_END_CONFIRM_REQUIRED" and error["action"] == "user_confirm"
    assert error["data"]["period"] == period and error["data"]["require_confirm"] is True
    assert error["data"]["unclosed_projects"] == project
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    close = _ok(_scoped(client, "POST", "/api/finance/month-close", a,
                        json={"period": period, "require_confirm": False}))
    _receipt(close, period)
    assert close["unclosed_projects"] == project
    assert _project_balances(db, a["id"]) == {PRODUCTION_COST: Decimal(2087), MAIN_BUSINESS_COST: Decimal(0)}
    after_preview = _preview(client, a, period)
    assert after_preview["closed_state"]["closed"] is True
    assert after_preview["closed_state"]["period"] == period
    assert after_preview["force_review"]["account_period_id"] == close["account_period_id"]
    db.rollback()
    after = _physical_snapshot(db.get_bind())
    replay = _ok(_scoped(client, "POST", "/api/finance/month-close", a,
                         json={"period": period, "require_confirm": True}))
    _receipt(replay, period)
    assert replay["idempotent_replay"] is True and replay["account_period_id"] == close["account_period_id"]
    assert replay["curr_vat"] is None and replay["target_income_tax"] is None
    assert _preview(client, b, period)["closed_state"]["closed"] is False
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == after
