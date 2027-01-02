"""Actual SDK purchase-return preview: evidence, authority and original receipt, no writes."""
from decimal import Decimal

import pytest

from tests.integration.test_ledger_identity import _scoped
from tests.integration.test_purchase_advance_reversal_source import _call, _other_account
from tests.integration.test_purchase_invoice_linked_advance_result import _physical, _snapshot
from tests.integration.test_purchase_return_source_authority import (
    CASES, assert_return_refusal, prepare_return_case, select_actual_mcp,
)

D = Decimal


@pytest.mark.parametrize("case", CASES)
def test_return_preview_checks_the_same_purchase_and_named_advance_facts(client, db, fresh_tables, monkeypatch, case):
    h, aid, oid, _, advance_id, detail, legacy, payload = prepare_return_case(client, db, case)
    context = select_actual_mcp(db, aid, monkeypatch)
    try:
        args = {"order_id": oid, **payload, "dry_run": True}
        before = _snapshot(db)
        preview = _call("return_purchase_order", args)
        assert _snapshot(db) == before
        if case == "company":
            assert preview["ok"] and preview["dry_run"] and preview["preview_scope"] == "source_facts", preview
            assert preview["order_id"] == oid and preview["return_date"] == payload["return_date"]
            assert D(str(preview["amount_with_tax"])) == D("25.00")
            assert D(preview["cost_return"]) == D("25.00") and D(preview["input_vat_reversal"]) == 0
            assert preview["idempotent_replay"] is False and "return_receipt" not in preview
            assert "未写入、未发起确认" in preview["message"] and "confirm_token" not in preview
            assert "尚未记账" in preview["accounting_hint"]
            response = client.post(f"/api/purchases/{oid}/return", headers=h, json=payload)
            assert response.status_code == 200, response.text
            receipt = response.json()["data"]["return_receipt"]
            after = _snapshot(db)
            replay = _call("return_purchase_order", args)
            assert replay["ok"] and replay["dry_run"] and replay["preview_scope"] == "original_receipt"
            assert replay["status"] == "already_recorded" and replay["idempotent_replay"] is True
            assert replay["return_receipt"] == receipt and "confirm_token" not in replay
            assert "本次只读回执" in replay["accounting_hint"]
            assert D(str(replay["amount_with_tax"])) == D(receipt["total_with_tax"])
            assert after != before and _snapshot(db) == after
            changed = _call("return_purchase_order", {**args, "reason": "不同原次事实"})
            assert changed["error"]["code"] == "DUPLICATE_ENTRY", changed
            assert changed["error"]["data"] == {"details": "同一稳定键的原次退货事实不同或证据冲突。本次没有登记，请核对原单。"}
            assert _snapshot(db) == after
        else:
            assert "error" in preview and "confirm_token" not in preview, preview
            assert_return_refusal(preview["error"], case, oid, advance_id, detail)
            assert _snapshot(db) == before
        if legacy is not None:
            assert _physical(legacy[0]) == legacy[1]
        else:
            assert case in {"company", "active"}
    finally:
        context.init_default_account()


def test_return_preview_requires_current_authorization_and_same_ledger(client, db, fresh_tables, monkeypatch):
    _, aid, oid, _, _, _, _, payload = prepare_return_case(client, db, "company")
    other = _other_account(client, aid)
    context = select_actual_mcp(db, aid, monkeypatch)
    args = {"order_id": oid, **payload, "dry_run": True}
    try:
        before = _snapshot(db)
        # Actual selected context does not grant any permission when its
        # credential disappears. No fake grant, no alternate account lookup.
        with monkeypatch.context() as missing_login:
            missing_login.delenv("INVENTORY_MCP_ACCESS_TOKEN", raising=True)
            denied = _call("return_purchase_order", args)
            assert denied["error"]["code"] == "AUTH_REQUIRED", denied
            assert _snapshot(db) == before
        context.init_default_account()
        unselected = _call("return_purchase_order", args)
        assert unselected["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED", unselected
        assert _snapshot(db) == before
        select_actual_mcp(db, other, monkeypatch)
        wrong_scope_before = _snapshot(db)
        cross = _call("return_purchase_order", args)
        assert cross["error"]["code"] == "ORDER_NOT_FOUND", cross
        assert cross["error"]["data"] == {"order_type": "采购单", "order_id": oid}
        assert _snapshot(db) == wrong_scope_before
    finally:
        context.init_default_account()


def test_return_preview_in_readable_archived_ledger_cannot_authorize_posting(client, db, fresh_tables, monkeypatch):
    _, aid, oid, _, _, _, _, payload = prepare_return_case(client, db, "company")
    book = next(row for row in client.get("/api/accounts").json() if row["id"] == aid)
    archived = _scoped(client, "POST", f"/api/accounts/{aid}/lifecycle", book,
                       json={"state": "archived", "reason": "隔离只读预演授权证据"})
    assert archived.status_code == 200, archived.text
    archived_book = archived.json()
    assert archived_book["lifecycle_state"] == "archived" and archived_book["lifecycle_revision"] == book["lifecycle_revision"] + 1
    # The same account is still readable at its actual new revision. Here the
    # dry-run write intent, not selection or lookup, is what must be rejected.
    readable = _scoped(client, "GET", f"/api/purchases/{oid}", archived_book)
    assert readable.status_code == 200, readable.text
    context = select_actual_mcp(db, aid, monkeypatch)
    try:
        before = _snapshot(db)
        denied = _call("return_purchase_order", {"order_id": oid, **payload, "dry_run": True})
        assert denied["error"]["code"] == "LEDGER_READ_ONLY", denied
        assert _snapshot(db) == before
    finally:
        context.init_default_account()
