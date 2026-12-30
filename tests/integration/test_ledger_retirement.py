"""真 HTTP 账套删除入口：合成资料、总账引用和业务原次必须保留。"""
import time
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from commands.confirmation import PendingCommand, pending_command_store
from models import Account, DeletedLedgerIdentity, InvoiceIntake, OperationLog
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance
from tests.integration.test_ledger_identity import _error, _new, _retire, _scoped


def _expect_protected(client, book, label):
    reply = _retire(client, book)
    assert reply.status_code == 409, reply.text
    assert reply.json()["error"]["code"] == "ACCOUNT_HAS_BUSINESS_DATA"
    assert reply.json()["error"]["data"]["label"] == label
    assert next(row for row in client.get("/api/accounts").json()
                if row["id"] == book["id"])["ledger_uid"] == book["ledger_uid"]


def test_real_intake_preserves_original_on_retirement_denial(client, db):
    book = _new(client, "retirement-intake")
    file_bytes = b"%PDF-1.4\n% synthetic preserved invoice draft\n%%EOF"
    response = _scoped(client, "POST", "/api/intakes/upload", book,
                       files={"file": ("intake-original.pdf", file_bytes, "application/pdf")})
    assert response.status_code == 200, response.text
    intake_id = response.json()["id"]

    _expect_protected(client, book, "收件原件")
    row = db.get(InvoiceIntake, intake_id)
    assert row.account_id == book["id"]
    original = _scoped(client, "GET", f"/api/intakes/{intake_id}/file", book)
    assert original.status_code == 200, original.text
    assert original.content == file_bytes


def test_initialized_legacy_ledger_is_not_discarded_or_inferred_on_retirement(client, db):
    original = Account(name="待核实的账套原件", type="company", code="retirement-legacy-gl",
                       taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
    db.add(original)
    db.flush()
    ledger = Ledger(name="待核实的假账总账", type="company", code=original.code, taxpayer_type_l3="small_scale")
    db.add(ledger)
    db.commit()
    book = next(row for row in client.get("/api/accounts").json() if row["id"] == original.id)
    _expect_protected(client, book, "待核对的历史总账")
    assert db.query(Ledger).filter(Ledger.code == book["code"]).one().name == "待核实的假账总账"



def test_unfinished_approval_is_kept_on_retirement_denial(client):
    book = _new(client, "retirement-pending")
    token = uuid.uuid4().hex
    pending_command_store.put(PendingCommand(
        token=token, command_name="CreateNoInvoiceSaleWithReceipt", summary="合成原次待处理",
        payload={"_ledger_uid": book["ledger_uid"]}, created_at=time.time(), account_id=book["id"],
    ))
    _expect_protected(client, book, "待处理的确认")
    assert pending_command_store.get(token).account_id == book["id"]


def test_existing_empty_retirement_preserves_audit_and_does_not_reuse_uid(client, db):
    book = _new(client, "retirement-empty")
    ledger = db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).one()
    charts = {row.id for row in db.query(LedgerAccount).filter_by(ledger_id=ledger.id)}
    assert charts and db.query(LedgerAccountBalance).filter(
        LedgerAccountBalance.ledger_account_id.in_(charts)).count() == len(charts)
    not_confirmed = _scoped(client, "DELETE", f"/api/accounts/{book['id']}", book,
                            json={"confirm_retirement": False, "reason": "没有同意"})
    assert not_confirmed.status_code == 422, not_confirmed.text
    assert db.get(DeletedLedgerIdentity, book["ledger_uid"]) is None
    actual = _retire(client, book)
    assert actual.status_code == 200, actual.text
    assert actual.json() == {"message": "空账已注销，不可恢复", "account_id": book["id"], "retired": True}
    retired = db.get(DeletedLedgerIdentity, book["ledger_uid"])
    assert retired.account_id == book["id"]
    assert retired.deleted_at is not None
    assert db.get(Account, book["id"]).code == book["code"]
    assert {row.id for row in db.query(LedgerAccount).filter_by(ledger_id=ledger.id)} == charts
    assert [row.operation for row in db.query(OperationLog).filter_by(
        account_id=book["id"], entity_type="account").order_by(OperationLog.id)] == ["create", "delete"]
    assert all(row["id"] != book["id"] for row in client.get("/api/accounts").json())
    _error(_scoped(client, "GET", "/api/expenses", book))
    _error(_scoped(client, "POST", f"/api/accounts/{book['id']}/lifecycle", book,
                   json={"state": "active", "reason": "合成旧卡", "confirm_reenable": True}))

    duplicate = Account(ledger_uid=book["ledger_uid"], name="不能复用的合成身份",
                        type="company", code="existing-retired-candidate",
                        taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
    db.add(duplicate)
    with pytest.raises(IntegrityError, match="retired ledger identity|existing ledger identity"):
        db.flush()
    db.rollback()
    assert db.get(DeletedLedgerIdentity, book["ledger_uid"]) is not None


def test_closed_and_reopened_actual_ledger_has_revision_bound_http_access(client, db):
    book = _new(client, "lifecycle-http-admin")
    path = f"/api/accounts/{book['id']}/lifecycle"
    blocked = _scoped(client, "POST", path, book,
                      json={"state": "disabled", "reason": " "})
    assert blocked.status_code == 422
    done = _scoped(client, "POST", path, book, json={"state": "archived", "reason": "先归档后正常复启"})
    assert done.status_code == 200, done.text
    archived = done.json()
    assert archived["lifecycle_revision"] == book["lifecycle_revision"] + 1
    assert archived["lifecycle_state"] == "archived"
    _error(_scoped(client, "GET", "/api/expenses", book))
    assert _scoped(client, "GET", "/api/expenses", archived).status_code == 200
    blocked = _scoped(client, "POST", path, archived, json={"state": "active", "reason": "缺真实确认"})
    assert blocked.status_code == 422, blocked.text
    reopened = _scoped(client, "POST", path, archived,
                       json={"state": "active", "reason": "独立合成主管授权复启", "confirm_reenable": True})
    assert reopened.status_code == 200, reopened.text
    current = reopened.json()
    assert current["lifecycle_revision"] == archived["lifecycle_revision"] + 1
    assert current["lifecycle_state"] == "active"
    assert _scoped(client, "GET", "/api/expenses", current).status_code == 200
    assert [row.operation for row in db.query(OperationLog).filter_by(
        account_id=book["id"], entity_type="account").order_by(OperationLog.id)] == ["create", "update", "update"]
