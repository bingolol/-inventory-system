"""Existing wire-contract checks for restricted frontend readback paths.

All HTTP actions use the real isolated application and a synthetic selected
ledger. Only the device-local OS credential store is simulated on Linux.
"""
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from errors import BusinessError, ErrorCode
from mcp_server import tools
from models_facts import PendingNoInvoiceAttempt
from services import mcp_access
from services.business_attempts import normalize_request
import json
from test_support.auth import ensure_test_user, issue_test_token, test_auth_headers as authenticated_headers, TEST_ADMIN_USERNAME
from tests.helpers import get_account_id, make_headers
from tests.integration.test_ledger_identity import _headers, _new, _physical_snapshot
from tests.integration.test_mcp_device_pairing import (
    _approve, _at, _login, _pending, _select, safe_fake_vault,  # noqa: F401 - imported pytest fixture
)
from tests.integration.test_no_invoice_sale import _customer_id, _post_no_invoice_sale, _seed_stock


@pytest.fixture(autouse=True)
def _isolated(fresh_tables):
    yield


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


@pytest.mark.parametrize("local_cleanup", [True, False])
def test_revocation_readback_returns_actual_public_grant_not_secret(client, db, monkeypatch, safe_fake_vault, local_cleanup):
    book = _new(client, "合成撤权响应")
    owner = _login(client)
    pair = _pending(client, book, owner, "read_write")
    approved = _approve(client, book, owner, pair)
    assert approved.status_code == 200, approved.text
    _select(monkeypatch, pair)
    assert tools.list_products({})["products"] == []
    pairing_id = pair["pairing_id"]
    path = f"/api/mcp-access/{pairing_id}"
    ordinary = ensure_test_user(db, username="synthetic-revocation-nonowner", account_id=book["id"],
                                role="user")
    other = {"Authorization": f"Bearer {issue_test_token(db, ordinary)}"}
    failed = client.request("DELETE", path, headers=other, bind_ledger=False)
    assert failed.status_code == 404, failed.text
    assert pairing_id not in failed.text
    db.expire_all()
    assert db.get(models.McpDeviceGrant, pairing_id).revoked_at is None
    assert pairing_id in {key[1] for key in safe_fake_vault}

    if not local_cleanup:
        error, save, load, _remove = mcp_access._vault()

        def cleanup_failed(workspace, actual_id):
            assert actual_id == pairing_id
            raise error("合成系统安全存储清理失败")

        monkeypatch.setattr(mcp_access, "_vault", lambda: (error, save, load, cleanup_failed))
    result = _ok(client.request("DELETE", path, bind_ledger=False,
                              headers={"Authorization": "Bearer " + owner["access_token"]}))
    expected = {
        "pairing_id": pairing_id, "account_id": book["id"], "ledger_uid": book["ledger_uid"],
        "client_name": "假账助手设备", "access": "read_write", "status": "revoked",
        "local_secret_removed": local_cleanup,
    }
    assert result == expected
    assert type(result["local_secret_removed"]) is bool
    db.expire_all()
    saved = db.get(models.McpDeviceGrant, pairing_id)
    assert saved.revoked_at is not None and saved.code_hash is None and saved.access_hash is None
    assert saved.access_expires_at is None
    assert (pairing_id not in {key[1] for key in safe_fake_vault}) is local_cleanup
    with pytest.raises(BusinessError) as denied:
        tools.list_products({})
    assert denied.value.code == ErrorCode.AUTH_TOKEN_INVALID
    listed = _ok(_at(client, book, owner, "GET", "/api/mcp-access"))
    assert listed == {"items": [{k: v for k, v in expected.items() if k != "local_secret_removed"}]}
    before = _snapshot(db)
    repeat = _ok(client.request("DELETE", path, bind_ledger=False,
                               headers={"Authorization": "Bearer " + owner["access_token"]}))
    assert repeat == expected and _snapshot(db) == before


def _prepare_sample(client, entry, headers):
    if entry == "inventory_adjust":
        # 分类必须取真实已过账采购，不能以新建商品或旧默认科目冒充。
        product = _seed_stock(client, quantity=1, unit_price="25.50")
        # 原业务仍盘盈2件、51元；已有1件原库存，所以实际盘点目标为3件。
        return {"product_id": product, "quantity": 3, "adjust_date": "2026-06-10",
                "reason": "合成实物盘盈", "unit_cost": 25.5, "approved": False}
    product = _seed_stock(client, quantity=2, unit_price="25.50")
    sale = _ok(_post_no_invoice_sale(client, customer_id=_customer_id(client),
                items=[{"product_id": product, "quantity": 1, "gross_unit_price": "113.00"}]))
    return {"order_id": sale["data"]["sale_id"], "return_date": "2026-06-10",
            "reason": "合成原单实际退货", "items": [{"product_id": product, "quantity": 1}]}


@pytest.mark.parametrize("entry", ["inventory_adjust", "sale_return"])
def test_attempt_readback_preserves_entry_review_and_committed_receipt(client, db, entry):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    base = f"/api/business-attempts/{entry}"
    assert _ok(client.get(base, headers=headers)) == {"attempt": None}
    create = _ok(client.post(base, headers=headers, json=_prepare_sample(client, entry, headers)))
    reserved = create["attempt"]
    assert create["created"] is True and not create["replay"]
    assert set(reserved) == {"attempt_id", "entry", "scope_state", "requires_reauthorization",
                             "review_fingerprint", "state", "review", "original_facts_available"}
    assert reserved["entry"] == entry and reserved["state"] == "reserved"
    assert reserved["scope_state"] == "current" and reserved["requires_reauthorization"] is False
    assert reserved["original_facts_available"] is True and reserved["review_fingerprint"]
    before = _snapshot(db)
    assert _ok(client.get(base, headers=headers)) == {"attempt": reserved}
    assert _snapshot(db) == before

    # A separate authorized ledger and a different real user of the same
    # ledger see no original attempt, rather than another user's receipt.
    other = _new(client, "合成原次隔离乙")
    user = ensure_test_user(db, username="synthetic-attempt-other-user", account_id=aid, role="user")
    user_header = {**headers, "Authorization": f"Bearer {issue_test_token(db, user)}"}
    baseline = _snapshot(db)
    assert _ok(client.get(base, headers=_headers(other))) == {"attempt": None}
    assert _ok(client.get(base, headers=user_header)) == {"attempt": None}
    assert _snapshot(db) == baseline

    actual = _ok(client.post(f"{base}/{reserved['attempt_id']}/execute", headers=headers))["attempt"]
    assert actual["entry"] == entry and actual["state"] == "committed"
    assert actual["attempt_id"] == reserved["attempt_id"] and actual["original_facts_available"]
    assert set(actual) == {"attempt_id", "entry", "scope_state", "requires_reauthorization",
                           "review_fingerprint", "state", "receipt", "original_facts_available"}
    assert actual["receipt"]
    if entry == "inventory_adjust":
        receipt = actual["receipt"]["original_receipt"]
        assert receipt["delta"] == "2" and Decimal(receipt["amount"]) == Decimal("51.00")
        assert receipt["adjustment_id"] > 0 and receipt["transition_voucher_id"] > 0
    else:
        receipt = actual["receipt"]
        assert receipt["order_id"] == reserved["review"]["order_id"]
        assert receipt["return_id"] > 0 and receipt["move_id"] > 0
        assert Decimal(receipt["total_with_tax"]) == Decimal("113.00")
    after = _snapshot(db)
    assert _ok(client.get(base, headers=headers)) == {"attempt": actual}
    assert _snapshot(db) == after


def test_attempt_readback_preserves_unknown_historical_fingerprint_without_inserting_defaults(client, db):
    # Explicit historical control row from the old storage format. Its
    # normalized request is real, but source identity was never recorded.
    # This is fixture initialization on the independent test session, not
    # mutation of an attempt already created by the production command.
    import database
    from workspace import get_test_run_id
    aid = get_account_id()
    headers = {**make_headers(account_id=aid), **authenticated_headers(account_id=aid, db=db)}
    health = _ok(client.get("/api/health"))
    assert health["test_run_id"] == get_test_run_id()
    assert not isinstance(db, database.SecureSession) and db.get_bind().url == database.get_engine().url
    base = "/api/business-attempts/inventory_adjust"
    payload = _prepare_sample(client, "inventory_adjust", headers)
    user = db.query(models.User).filter_by(username=TEST_ADMIN_USERNAME).one()
    account = db.get(models.Account, aid)
    attempt_id, key = uuid4().hex, "synthetic-history-" + uuid4().hex
    normalized, _, day = normalize_request("inventory_adjust", payload, key)
    db.add(PendingNoInvoiceAttempt(attempt_id=attempt_id,
        workspace_id=health["identity"]["workspace_id"], ledger_uid=account.ledger_uid,
        user_id=user.id, account_id=aid, entry="inventory_adjust", request_key=key,
        request_json=json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
        business_date=day))
    db.commit()
    before = _snapshot(db)
    result = _ok(client.get(base, headers=headers))["attempt"]
    assert set(result) == {"attempt_id", "entry", "scope_state", "requires_reauthorization",
                           "review_fingerprint", "state", "review", "original_facts_available"}
    assert result["entry"] == "inventory_adjust" and result["attempt_id"] == attempt_id
    assert result["scope_state"] == "unknown" and result["state"] == "needs_review"
    assert result["review_fingerprint"] is None and result["original_facts_available"] is False
    assert "receipt" not in result and "can_discard_not_recorded" not in result
    assert _snapshot(db) == before


def test_expense_request_lookup_preserves_full_row_types_reversal_and_ledger_scope(client, db):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    other = _new(client, "合成费用响应隔离")
    key = "expense-response-" + uuid4().hex
    body = {"functional_category": "管理费用", "category": "房租", "amount": "101.25",
            "expense_date": "2026-09-10", "payment_method": "company", "description": "合成费用回执",
            "request_id": key}
    expense = _ok(client.post("/api/expenses", json=body, headers=headers))["entity_id"]
    foreign = _ok(client.post("/api/expenses", json={**body, "amount": "777.50"}, headers=_headers(other)))["entity_id"]
    assert foreign != expense

    def expected_row(reversed_value=False, legacy=False):
        db.expire_all()
        row = db.get(models.Expense, expense)
        return {
            "id": expense, "account_id": aid, "category": "房租", "functional_category": "管理费用",
            "amount": 101.25, "expense_date": "2026-09-10T00:00:00", "has_invoice": False,
            "payment_method": "company", "payment_status": "unpaid", "has_active_payment": False,
            "is_reversed": reversed_value, "description": None if legacy else "合成费用回执",
            "image_url": "", "created_at": None if legacy else row.created_at.isoformat(),
        }

    for reversed_value in (False, True):
        if reversed_value:
            _ok(client.post(f"/api/expenses/{expense}/reverse", headers=headers))
        before = _snapshot(db)
        result = _ok(client.get("/api/expenses", params={"request_id": key}, headers=headers))
        assert result == {"total": 1, "items": [expected_row(reversed_value)],
                          "amount_total": "0.00" if reversed_value else "101.25"}
        assert type(result["items"][0]["amount"]) is float
        assert type(result["items"][0]["is_reversed"]) is bool
        assert _ok(client.get("/api/expenses", params={"request_id": key + "-missing"}, headers=headers)) == {
            "items": [], "total": 0, "amount_total": "0.00"}
        other_result = _ok(client.get("/api/expenses", params={"request_id": key}, headers=_headers(other)))
        assert other_result["total"] == 1 and other_result["items"][0]["id"] == foreign
        assert other_result["items"][0]["amount"] == 777.5
        assert _snapshot(db) == before

    # These are nullable historical display fields, not amounts to be invented.
    row = db.get(models.Expense, expense)
    assert isinstance(row.created_at, datetime)
    db.load_history((row, {"description": None, "image_url": None, "created_at": None}))
    before = _snapshot(db)
    result = _ok(client.get("/api/expenses", params={"request_id": key}, headers=headers))
    assert result == {"total": 1, "items": [expected_row(True, legacy=True)], "amount_total": "0.00"}
    assert _snapshot(db) == before
