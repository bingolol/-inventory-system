"""Synthetic HTTP independent wire comparisons for action-receipt edge cases."""
from datetime import date
from decimal import Decimal
import json

import fastapi.routing
from fastapi.encoders import jsonable_encoder

from factories import api_create_bank_account, api_create_product
from helpers import make_headers, get_account_id
from models import OpeningBalance
from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot
from tests.integration.test_no_invoice_sale import _seed_stock


def _capture(monkeypatch):
    source = fastapi.routing.serialize_response
    seen = []

    async def capture(**kwargs):
        value = kwargs["response_content"]
        if isinstance(value, dict):
            seen.append(jsonable_encoder(value))
        return await source(**kwargs)

    monkeypatch.setattr(fastapi.routing, "serialize_response", capture)
    return seen


def _exact(response, seen):
    assert response.status_code == 200, response.text
    value = response.json()
    def canonical(obj):
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert canonical(value) == canonical(seen[-1])
    return value


def test_opening_detail_legacy_null_and_wrong_scope(client, db, fresh_tables, monkeypatch):
    h = make_headers(account_id=get_account_id())
    old = OpeningBalance(account_id=get_account_id(), date_l1=date(2025, 12, 31),
                         bank_balance_l1=Decimal("50.25"), paid_in_capital_l1=Decimal("50.25"))
    db.add(old)
    db.commit()
    ident = old.id
    seen = _capture(monkeypatch)
    endpoint = f"/api/opening-balances/{ident}"
    actual = _exact(client.get(endpoint, headers=h), seen)
    assert actual["journal_move_id"] is None and actual["bank_allocation_status"] is None
    assert actual["bank_allocation_evidence_status"] == "unknown"
    assert actual["bank_items"] == [] and not actual["can_bind"]
    assert actual["bank_balance"] == 50.25
    other = _new(client, "回执核验期初异账")
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    assert _scoped(client, "GET", endpoint, other).status_code == 404
    assert client.get("/api/opening-balances/999999", headers=h).status_code == 404
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before


def test_reverse_unapproved_inventory_exact_null_and_duplicate_rejected(client, db, fresh_tables, monkeypatch):
    h = make_headers(account_id=get_account_id())
    missing, _ = api_create_product(client, h, name="合成未核实分类盘点")
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    rejected = client.put(f"/api/inventory/{missing}", headers=h, json={
        "quantity": 3, "unit_cost": "60", "adjust_date": "2026-08-15",
        "reason": "合成盘盈", "idempotency_key": "audit-unclassified-adjustment", "approved": False})
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING"
    assert error["data"]["field"] == "inventory_account_code"
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before

    # 入库1件60元的真实采购证明存货科目；仍盘盈3件、180元而非改变原业务金额。
    p = _seed_stock(client, quantity=1, unit_price="60.00")
    response = client.put(f"/api/inventory/{p}", headers=h, json={
        "quantity": 4, "unit_cost": "60", "adjust_date": "2026-08-15",
        "reason": "合成盘盈", "idempotency_key": "audit-unapproved-adjustment", "approved": False})
    assert response.status_code == 200, response.text
    adj = response.json()["adjustment_id"]
    path = f"/api/inventory/{p}/adjustments/{adj}"
    seen = _capture(monkeypatch)
    body = {"reason": "合成原单复核冲回"}
    result = _exact(client.post(path + "/reverse", headers=h, json=body), seen)
    assert result["journal_reversed"] is True and result["approval_reversed"] is False
    original = result["original_receipt"]
    assert original["product_id"] == p and original["adjustment_id"] == adj
    assert Decimal(original["delta"]) == Decimal("3") and Decimal(original["amount"]) == Decimal("180.00")
    assert Decimal(original["target_quantity"]) == Decimal("4")
    assert original["original_facts_available"] is True and original["transition_voucher_id"] > 0
    assert Decimal(result["current"]["quantity"]) == Decimal("1")
    assert Decimal(result["current"]["total_value"]) == Decimal("60.00")
    assert result["current"]["approval_voucher_id"] is None and result["current"]["approval_date"] is None
    assert result["current"]["reversed"] is True
    readback = _exact(client.get(path, headers=h), seen)
    assert readback["original_receipt"] == result["original_receipt"]
    assert readback["current"] == result["current"]
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    duplicate = client.post(path + "/reverse", headers=h, json=body)
    assert duplicate.status_code in (409, 422), duplicate.text
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before


def test_fee_confirmation_and_revision_success_exact_replay_and_conflict(client, db, fresh_tables, monkeypatch):
    h = make_headers(account_id=get_account_id())
    seen = _capture(monkeypatch)
    bank, _ = api_create_bank_account(client, h, name="原件回执核对银行")
    statement = _exact(client.post("/api/bank/statement", headers=h, json={
        "bank_account_id": bank, "period_start": "2026-03-01", "period_end": "2026-03-31",
        "opening_balance": "0", "closing_balance": "7", "basis_source_type": "system_query",
        "basis_source_detail": "合成实际银行原件", "basis_confirmed": True,
        "lines": [{"transaction_date": "2026-03-10", "amount": "7", "description": "银行利息结息"}]}), seen)
    scope = {"period": "2026-03", "bank_account_id": bank, "statement_id": statement["id"]}
    rec = _exact(client.post("/api/bank/reconcile", headers=h, params=scope), seen)
    detail = _exact(client.get("/api/bank/reconciliation", headers=h, params=scope), seen)
    item, = detail["items"]
    fee = f"/api/bank/reconciliation/{rec['id']}/items/{item['id']}/confirm-fee"
    body = {"statement_line_id": item["statement_line_id"], "fee_kind": "interest_income",
            "basis": "实际银行原件证明此行确为银行结息"}
    first = _exact(client.post(fee, headers=h, json=body), seen)
    assert first["idempotent_replay"] is False and first["item_id"] == item["id"]
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    repeat = _exact(client.post(fee, headers=h, json=body), seen)
    assert repeat == {**first, "idempotent_replay": True}
    denied = client.post(fee, headers=h, json={**body, "basis": "另一依据"})
    assert denied.status_code in (409, 422), denied.text
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before
    # Real cash registration makes the original reconciliation stale.
    reg = client.post("/api/bank/entry", headers=h, json={
        "entry_type": "interest_income", "amount": "7", "transaction_date": "2026-03-10",
        "bank_account_id": bank})
    assert reg.status_code == 200, reg.text
    path = f"/api/bank/reconciliation/{rec['id']}/revise"
    reason = {"reason": "核对原件确认本息已经正式登记"}
    successor = _exact(client.post(path, headers=h, json=reason), seen)
    assert successor["id"] != rec["id"] and successor["supersedes_id"] == rec["id"]
    assert successor["idempotent_replay"] is False
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    replay = _exact(client.post(path, headers=h, json=reason), seen)
    assert replay == {**successor, "idempotent_replay": True}
    denied = client.post(path, headers=h, json={"reason": "另一个更正依据"})
    assert denied.status_code in (409, 422), denied.text
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before
