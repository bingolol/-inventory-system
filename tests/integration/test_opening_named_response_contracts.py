"""Exact real authorized opening wire, including previous/blocked/null variants."""
from decimal import Decimal

import pytest
from pydantic import ValidationError
from schemas.action_receipts import OpeningBalanceCreatedOut, OpeningBalancePreviewOut
from tests.integration.test_action_receipt_edge_review_0d2c519 import _capture, _exact
from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot
from tests.integration.test_opening_correction_478 import _opening_payload


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


def test_real_opening_create_preview_bind_readback_and_bank_wire(client, db, fresh_tables, monkeypatch):
    a = _new(client, "真实期初接口甲账")
    b = _new(client, "真实期初接口乙账")
    seen = _capture(monkeypatch)
    root = "/api/opening-balances"

    def call(method, path, book=a, **kwargs):
        return _scoped(client, method, path, book, **kwargs)

    seed = _opening_payload("2026-01-01", bank="100", paid="100", force=False)
    original = _exact(call("POST", root, json=seed), seen)
    original_id = original["entity_id"]
    original_data = original["data"]
    voucher = original_data["journal_move_id"]
    assert original["success"] is True and original["operation"] == "create"
    assert original["entity_type"] == "opening_balance" and original_data["account_id"] == a["id"]
    assert original_data["id"] == original_id and voucher > 0
    assert original_data["existing_fact_readback"] is False
    assert original_data["bank_allocation_status"] == "pending"
    assert original_data["bank_allocation_evidence_status"] == "known" and original_data["bank_items"] == []
    before = _snapshot(db)
    same = _exact(call("POST", root, json=seed), seen)
    assert same["entity_id"] == original_id and same["data"]["existing_fact_readback"] is True
    assert same["data"]["journal_move_id"] == voucher and _snapshot(db) == before
    for invalid in (
        {k: v for k, v in original.items() if k != "entity_id"},
        {**original, "entity_type": "sale_order"},
        {**original, "data": {**original_data, "existing_fact_readback": "false"}},
        {**original, "data": {k: v for k, v in original_data.items() if k != "accounts_receivable"}},
    ):
        with pytest.raises(ValidationError):
            OpeningBalanceCreatedOut.model_validate(invalid)

    bank_ids = []
    for name, number in [("合成甲银行", "WIRE-A"), ("合成乙银行", "WIRE-B")]:
        result = call("POST", "/api/bank-accounts", json={
            "bank_name": name, "account_number": number, "balance": "0"})
        assert result.status_code == 200, result.text
        bank_ids.append(result.json()["id"])
    before = _snapshot(db)
    listed = call("GET", "/api/bank-accounts")
    other = call("GET", "/api/bank-accounts", b)
    assert listed.status_code == other.status_code == 200
    assert other.json()["items"] == []
    items = listed.json()["items"]
    assert listed.json()["total"] == len(items) == 2
    assert [(row["id"], row["account_id"], row["bank_name"], row["account_number"]) for row in sorted(items,key=lambda row:row["id"])] == [
        (bank_ids[0], a["id"], "合成甲银行", "WIRE-A"),
        (bank_ids[1], a["id"], "合成乙银行", "WIRE-B"),
    ]
    assert _snapshot(db) == before

    parts = [{"bank_account_id": bank_ids[0], "amount": "40.00"},
             {"bank_account_id": bank_ids[1], "amount": "60.00"}]
    bound = _exact(call("POST", f"{root}/{original_id}/bind-banks", json={"bank_items": parts}), seen)
    assert bound["opening_id"] == original_id and bound["opening_reversed"] is False
    assert bound["bank_allocation_status"] == "allocated" and bound["idempotent_replay"] is False
    before = _snapshot(db)
    detail = _exact(call("GET", f"{root}/{original_id}"), seen)
    assert detail["id"] == original_id and detail["account_id"] == a["id"]
    assert detail["journal_move_id"] == voucher
    assert detail["bank_items"] == bound["bank_items"]
    assert len({row["allocation_id"] for row in detail["bank_items"]}) == 2
    active = call("GET", root).json()
    assert active == [detail]
    assert call("GET", f"{root}/{original_id}", b).status_code == 404
    assert _snapshot(db) == before

    target = {**_opening_payload("2026-02-01", bank="150", paid="150"),
              "bank_items": [{"bank_account_id": bank_ids[0], "amount": "60.00"},
                             {"bank_account_id": bank_ids[1], "amount": "90.00"}]}
    preview = _exact(call("POST", root + "/preview", json=target), seen)
    assert preview["can_apply"] is preview["requires_confirm"] is True
    assert preview["date"] == preview["after"]["date"] == target["date"]
    assert preview["review"]["account_id"] == a["id"] and preview["review"]["ledger_uid"] == a["ledger_uid"]
    assert preview["review"]["expected_current_ids"] == [original_id]
    assert preview["review"]["expected_preview_fingerprint"].startswith("auto:opening-preview:")
    assert preview["after"]["bank_items"] == target["bank_items"]
    assert preview["before"]["opening_total_assets"] == "100.00"
    assert preview["after"]["total_assets"] == "150.00" and preview["changes"]["total_assets"] == "50.00"
    assert _snapshot(db) == before
    for wrong in (
        {**preview, "can_apply": "true"},
        {**preview, "review": {k: v for k, v in preview["review"].items() if k != "ledger_uid"}},
        {**preview, "after": {k: v for k, v in preview["after"].items() if k != "total_assets"}},
        {**preview, "changes": {**preview["changes"], "total_assets": 50}},
    ):
        with pytest.raises(ValidationError):
            OpeningBalancePreviewOut.model_validate(wrong)

    blocked = _exact(call("POST", root + "/preview", json={**target, "paid_in_capital": "140"}), seen)
    assert blocked["can_apply"] is False and blocked["action"] == "blocked" and blocked["review"] is None
    assert any(reason["code"] == "BALANCE_SHEET_UNBALANCED" and reason["message"] for reason in blocked["blocked_reasons"])
    no_original = _exact(call("POST", root + "/preview", b, json=_opening_payload("2026-02-01", bank="80", paid="80")), seen)
    assert no_original["action"] == "create" and no_original["review"] is None
    assert no_original["before"] is no_original["changes"] is None and no_original["existing_openings"] == []
    assert _snapshot(db) == before

    review = preview["review"]
    created = _exact(call("POST", root, json={**target, "force": True,
        "expected_current_ids": review["expected_current_ids"],
        "expected_preview_fingerprint": review["expected_preview_fingerprint"]}), seen)
    assert created["entity_id"] != original_id and created["data"]["existing_fact_readback"] is False
    current = _exact(call("GET", f"{root}/{created['entity_id']}"), seen)
    assert current["account_id"] == a["id"] and Decimal(str(current["bank_balance"])) == Decimal("150")
    assert current == {key: val for key, val in created["data"].items() if key != "existing_fact_readback"}
    assert call("GET", root).json() == [current]
