"""Actual two-account wire facts for the named qualification and stocktake readers."""
from decimal import Decimal

from factories import api_create_opening_stock, api_create_product
from helpers import get_account_id, make_headers
from schemas.inventory_adjustment import InventoryAdjustmentReadOut
from schemas.qualification import QualificationAssessmentOut
from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _qualification(book):
    return f"/api/accounts/{book['id']}/qualification"


def test_qualification_named_read_actual_sources_and_nulls(client, db):
    a = _new(client, "合成资格来源甲账")
    b = _new(client, "合成资格来源乙账")
    facts = _ok(_scoped(client, "POST", f"{_qualification(a)}-facts", a, json={
        "caliber": "prepayment", "year": 2026, "quarter": 1,
        "employee_count": 23, "asset_input_value": "18", "asset_input_unit": "万元",
        "industry_restricted": False, "industry_source": "合成行业原表",
        "small_micro_declared": True, "source_file": "合成资格原件", "source_location": "第1页",
        "verify_status": "qualified",
    }))
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    day = {"ref_date": "2026-03-15"}
    result = _ok(_scoped(client, "GET", _qualification(a), a, params=day))
    assert set(result) == set(QualificationAssessmentOut.model_fields)
    assert result["status"] == "qualified" and result["ref_date"] == day["ref_date"]
    assert result["caliber"] == "prepayment" and result["employee_count"] == 23
    assert isinstance(result["total_assets"], str) and Decimal(result["total_assets"]) == 180000
    assert result["industry_restricted"] is False and result["small_micro_declared"] is True
    assert result["reject_reason"] == "" and result["missing_fields"] == [] and result["conflict_notes"] == []
    source, = result["sources"]
    assert source == {"fact_id": facts["id"], "caliber": "prepayment", "year": 2026, "quarter": 1,
                      "source_file": "合成资格原件", "source_location": "第1页", "verify_status": "qualified"}
    pending = _ok(_scoped(client, "GET", _qualification(b), b, params=day))
    assert set(pending) == set(result) and pending["status"] == "pending_review"
    assert pending["ref_date"] == day["ref_date"] and pending["caliber"] == "prepayment"
    assert all(pending[key] is None for key in (
        "employee_count", "total_assets", "industry_restricted", "small_micro_declared"))
    assert pending["sources"] == [] and pending["missing_fields"] and pending["reject_reason"] == ""
    denied = _scoped(client, "GET", _qualification(a), b, params=day)
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH", denied.text
    assert "合成资格原件" not in denied.text
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before


def test_inventory_named_read_actual_immutable_original_current_and_cross_scope(client, db, fresh_tables):
    h = make_headers(account_id=get_account_id())
    product, _ = api_create_product(client, h)
    api_create_opening_stock(client, h, [(product, 4, "60")], date="2026-06-14")
    change = _ok(client.put(f"/api/inventory/{product}", headers=h, json={
        "quantity": 3, "adjust_date": "2026-06-16", "reason": "合成实际盘亏一件",
        "idempotency_key": "named-original-read-contract", "approved": False,
    }))
    adj = change["adjustment_id"]
    path = f"/api/inventory/{product}/adjustments/{adj}"
    other = _new(client, "合成盘点异账")
    wrong_product, _ = api_create_product(client, h)
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    first = _ok(client.get(path, headers=h))
    assert InventoryAdjustmentReadOut.model_validate(first).model_dump() == first
    r = first["original_receipt"]
    c = first["current"]
    assert first["found"] is True
    assert r["product_id"] == product and r["adjustment_id"] == adj
    assert type(r["stock_move_id"]) is int and r["stock_move_id"] > 0
    assert type(r["transition_voucher_id"]) is int and r["transition_voucher_id"] > 0
    assert r["adjust_date"] == "2026-06-16" and r["direction"] == "loss"
    assert (Decimal(r["delta"]), Decimal(r["amount"]), Decimal(r["target_quantity"])) == (-1, 60, 3)
    assert r["original_facts_available"] is True and r["approval_voucher_id"] is None and r["approval_date"] is None
    assert c["posting_status"] == "posted" and c["reversed"] is False
    assert c["approval_voucher_id"] is None and c["approval_date"] is None
    assert (Decimal(c["quantity"]), Decimal(c["total_value"]), Decimal(c["average_cost"])) == (3, 180, 60)
    foreign = _scoped(client, "GET", path, other)
    wrong = client.get(f"/api/inventory/{wrong_product}/adjustments/{adj}", headers=h)
    for denied in (foreign, wrong):
        assert denied.status_code == 422 and denied.json()["error"]["code"] == "VALIDATION_ERROR", denied.text
        assert "original_receipt" not in denied.json()
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before

    approval = _ok(client.post(f"/api/inventory/{product}/approve", headers=h, json={
        "adj_id": adj, "disposition": "management", "approve_date": "2026-06-16",
    }))
    approved = _ok(client.get(path, headers=h))
    assert approved["original_receipt"] == r
    assert approved["current"]["approval_voucher_id"] == approval["move_id"]
    assert approved["current"]["approval_date"] == "2026-06-16"
    assert approved["current"]["posting_status"] == "posted" and approved["current"]["reversed"] is False

    _ok(client.post(f"{path}/reverse", headers=h, json={"reason": "合成原盘点正式冲回"}))
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    reversed_read = _ok(client.get(path, headers=h))
    assert reversed_read["original_receipt"] == r
    live = reversed_read["current"]
    assert live["posting_status"] == "reversed" and live["reversed"] is True
    assert live["approval_voucher_id"] is None and live["approval_date"] is None
    assert (Decimal(live["quantity"]), Decimal(live["total_value"]), Decimal(live["average_cost"])) == (4, 240, 60)
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
