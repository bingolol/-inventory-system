"""账本身份在真实 HTTP / MCP 和 SQLite 迁移上的合成回归。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
import time
from decimal import Decimal

import anyio
import pytest
from fastapi import Request
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError

import database

import models
from commands.confirmation import PendingCommand, pending_command_store
from errors import BusinessError, ErrorCode
from instance_identity import get_runtime_identity
from ledger_identity import LEDGER_UID_HEADER
from mcp_server import account_context, tools
from migrations import ledger_identity as migration
from models_finance import AccountMove


def _new(client, name):
    res = client.post("/api/accounts", json={
        "name": name, "code": name, "type": "company", "taxpayer_type": "small_scale",
        "urban_tax_rate_tier": "county",
    })
    assert res.status_code == 200, res.text
    return res.json()


def _headers(book):
    headers = {"X-Account-ID": str(book["id"]), LEDGER_UID_HEADER: book["ledger_uid"]}
    if "lifecycle_revision" in book:
        headers["X-Ledger-Revision"] = str(book["lifecycle_revision"])
    return headers


def _scoped(client, method, path, book, **kwargs):
    return client.request(method, path, headers=_headers(book), bind_ledger=False, **kwargs)


def _error(res, code=ErrorCode.LEDGER_IDENTITY_MISMATCH, status=409):
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code.value


def _retire(client, book):
    return _scoped(client, "DELETE", f"/api/accounts/{book['id']}", book,
                   json={"confirm_retirement": True, "reason": "合成空账确认不再使用"})


def _default(client):
    res = client.get("/api/accounts")
    assert res.status_code == 200, res.text
    return res.json()[0]


def test_deleted_ledger_headers_do_not_enter_new_company(client, db):
    first = _default(client)
    a = _new(client, "ledger-lifecycle-a")
    assert _retire(client, a).status_code == 200
    b = _new(client, "ledger-lifecycle-b")
    assert b["id"] > a["id"]
    assert b["ledger_uid"] not in {a["ledger_uid"], first["ledger_uid"]}
    before_b_logs = db.query(models.OperationLog).filter_by(account_id=b["id"]).count()

    expense = {
        "category": "办公用品", "functional_category": "管理费用", "expense_date": "2026-08-01",
        "amount": "58", "payment_method": "company", "payment_status": "unpaid",
        "description": "synthetic ledger-lifecycle",
    }
    _error(_scoped(client, "POST", "/api/expenses", a, json=expense))
    _error(client.request("POST", "/api/expenses", headers={"X-Account-ID": str(b["id"])},
                          bind_ledger=False, json=expense))
    db.expire_all()
    assert db.query(models.Expense).count() == 0
    assert db.query(AccountMove).count() == 0
    assert db.query(models.OperationLog).filter_by(account_id=b["id"]).count() == before_b_logs

    result = _scoped(client, "POST", "/api/expenses", b, json=expense)
    assert result.status_code == 200, result.text
    assert db.query(models.Expense).one().account_id == b["id"]
    assert db.query(models.Expense).one().amount_l1 == Decimal("58.00")
    assert _scoped(client, "GET", "/api/expenses", first).json()["items"] == []


def test_account_identity_survives_edit_and_membership_default_still_protected(client, db):
    from test_support.auth import ensure_test_user

    default = _default(client)
    book = _new(client, "ledger-edit")
    result = _scoped(client, "PUT", f"/api/accounts/{book['id']}", book,
                     json={"name": "ledger renamed"})
    assert result.status_code == 200, result.text
    assert result.json()["ledger_uid"] == book["ledger_uid"]
    member = ensure_test_user(db, username="new-ledger-member", password="fake-member-password", role="user")
    path = f"/api/accounts/{book['id']}/members"
    _error(_scoped(client, "POST", path, default, json={"user_id": member.id}))
    assert _scoped(client, "POST", path, book, json={"user_id": member.id}).status_code == 200
    assert any(row["user_id"] == member.id for row in _scoped(client, "GET", path, book).json())
    assert _scoped(client, "DELETE", f"{path}/{member.id}", book).status_code == 200
    assert not any(row["user_id"] == member.id for row in _scoped(client, "GET", path, book).json())
    result = _retire(client, default)
    _error(result, ErrorCode.ACCOUNT_DEFAULT_IN_USE, 409)
    _error(_scoped(client, "PUT", f"/api/accounts/{book['id']}", default, json={"name": "wrong"}))
    assert any(row["name"] == "ledger renamed" for row in client.get("/api/accounts").json())


def test_restored_branch_same_numeric_number_is_not_the_same_ledger(client, db, monkeypatch, tmp_path):
    # 模拟从分叉前的已提交快照恢复。两条历史分支允许出现同一内部编号，
    # 但任何一条分支生成的账本身份都不可跨分支写入。
    _default(client)
    snapshot = tmp_path / "branch-before-account.db"
    with closing(sqlite3.connect(db.bind.url.database)) as source, closing(sqlite3.connect(snapshot)) as restored:
        source.backup(restored)
    original = _new(client, "original-branch")
    restore_engine = create_engine(f"sqlite:///{snapshot}", connect_args={"check_same_thread": False})
    try:
        database.verify_schema_matches_models(restore_engine)
        restored_session = sessionmaker(bind=restore_engine)
        monkeypatch.setattr(database, "SessionLocal", restored_session)
        replacement = _new(client, "restored-branch")
        assert replacement["id"] == original["id"]
        assert replacement["ledger_uid"] != original["ledger_uid"]
        update = {"name": "must never transfer from original branch"}
        _error(_scoped(client, "PUT", f"/api/accounts/{original['id']}", original, json=update))
        _error(_scoped(client, "GET", "/api/expenses", original))
        _error(client.request("GET", "/api/expenses", bind_ledger=False,
                              headers={"X-Account-ID": str(original["id"])}))
        restored_book = next(book for book in client.get("/api/accounts").json()
                             if book["id"] == replacement["id"])
        assert restored_book["name"] == "restored-branch"
        assert restored_book["ledger_uid"] == replacement["ledger_uid"]
        resp = _scoped(client, "PUT", f"/api/accounts/{replacement['id']}", replacement, json={"name": "legitimate edit"})
        assert resp.status_code == 200, resp.text
    finally:
        restore_engine.dispose()


def test_delete_committing_after_http_preflight_cannot_leave_an_orphan(client, db, monkeypatch, tmp_path):
    from account_dep import get_operator
    from main import app

    _default(client)
    snapshot = tmp_path / "race-source.db"
    with closing(sqlite3.connect(db.bind.url.database)) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)
    engine = database._make_engine(f"sqlite:///{snapshot}")
    session = sessionmaker(bind=engine, class_=database.SecureSession)
    monkeypatch.setattr(database, "SessionLocal", session)
    reached, proceed = Event(), Event()
    a = _new(client, "race-ledger-a")

    async def hold_after_preflight(request: Request):
        if request.method == "POST" and request.url.path == "/api/products":
            if request.headers["X-Account-ID"] == str(a["id"]):
                reached.set()
                assert await anyio.to_thread.run_sync(proceed.wait, 10)
        return get_operator(request.headers["Authorization"])

    monkeypatch.setitem(app.dependency_overrides, get_operator, hold_after_preflight)
    product = {"name": "Synthetic preflight race", "sku": "LEDGER-RACE-TEST", "category": "服务",
               "unit": "件", "purchase_price": 2, "sale_price": 3, "min_stock": 0,
               "initial_stock": 0, "track_inventory": False}
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(_scoped, client, "POST", "/api/products", a, json=product)
            try:
                assert reached.wait(8), "expense/product request never passed ledger preflight"
                removed = _retire(client, a)
                assert removed.status_code == 200, removed.text
                b = _new(client, "race-ledger-b")
            finally:
                proceed.set()
            _error(pending.result(timeout=10))
        with session() as check:
            assert check.get(models.Account, a["id"]).ledger_uid == a["ledger_uid"]
            assert check.get(models.DeletedLedgerIdentity, a["ledger_uid"]).account_id == a["id"]
            assert check.query(models.Product).count() == 0
        successful = _scoped(client, "POST", "/api/products", b, json=product)
        assert successful.status_code == 200, successful.text
        with session() as check:
            assert check.query(models.Product).one().account_id == b["id"]
    finally:
        engine.dispose()


def test_mcp_keeps_selection_and_legacy_confirmation_cannot_be_rebound(client, monkeypatch):
    a, b = _default(client), _new(client, "ledger-mcp-b")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    identity = get_runtime_identity()["instance_id"]
    accounts = tools.get_connection_context({})["accounts"]
    assert {row["ledger_uid"] for row in accounts} == {a["ledger_uid"], b["ledger_uid"]}
    args = {"account_id": a["id"], "instance_id": identity, "ledger_uid": a["ledger_uid"]}
    assert tools.set_current_account(args)["current_account"]["ledger_uid"] == a["ledger_uid"]
    with pytest.raises(BusinessError) as missing:
        tools.set_current_account({**args, "account_id": b["id"], "ledger_uid": None})
    assert missing.value.code == ErrorCode.LEDGER_IDENTITY_MISMATCH
    with pytest.raises(BusinessError) as wrong:
        tools.set_current_account({**args, "account_id": b["id"]})
    assert wrong.value.code == ErrorCode.LEDGER_IDENTITY_MISMATCH
    assert account_context.require_account_id() == a["id"]

    pending_command_store.put(PendingCommand(
        token="legacy-number-only", command_name="old test card", summary="old approval",
        account_id=a["id"], operator="ai", payload={}, approved_at=time.time(),
    ))
    pending_command_store.put(PendingCommand(
        token="held-correctly", command_name="new test card", summary="new approval",
        account_id=a["id"], operator="ai", payload={"_ledger_uid": a["ledger_uid"]},
    ))
    seen = _scoped(client, "GET", "/api/confirm/pending", a).json()["pending"]
    assert [item["confirm_token"] for item in seen] == ["held-correctly"]
    assert _scoped(client, "GET", "/api/confirm/pending", b).json()["pending"] == []
    _error(_scoped(client, "POST", "/api/confirm/legacy-number-only", a),
           ErrorCode.ORDER_NOT_FOUND, 404)
    _error(_scoped(client, "POST", "/api/confirm/held-correctly", b),
           ErrorCode.ORDER_NOT_FOUND, 404)
    assert _scoped(client, "POST", "/api/confirm/held-correctly", a).status_code == 200
    assert tools.get_pending_confirmations({})["pending"][0]["approved"] is True


def test_legacy_database_preserves_relations_and_historical_high_water(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.exec_driver_sql("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, code TEXT)")
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES accounts(id))")
            conn.exec_driver_sql("CREATE TABLE old_audit (id INTEGER PRIMARY KEY, account_id INTEGER)")
            conn.exec_driver_sql("INSERT INTO accounts VALUES (3, 'Original', 'subject-3')")
            conn.exec_driver_sql("INSERT INTO users VALUES (2, 3)")
            conn.exec_driver_sql("INSERT INTO old_audit VALUES (4, 10)")
        with pytest.raises(database.SchemaMismatchError, match=r"accounts\.ledger_uid"):
            database.verify_schema_matches_models(engine)
        assert "ledger_uid" not in {c["name"] for c in inspect(engine).get_columns("accounts")}
        models.AccountIdHighWater.__table__.create(engine)
        migration.run(engine)
        with engine.connect() as conn:
            first = conn.execute(text("SELECT id, name, code, ledger_uid FROM accounts")).one()
            assert first[:3] == (3, "Original", "subject-3")
            assert len(first.ledger_uid) == 32
            assert conn.execute(text("SELECT account_id FROM users")).scalar_one() == 3
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert conn.execute(text("SELECT max_account_id FROM account_id_high_water")).scalar_one() == 10
        migration.run(engine)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT ledger_uid FROM accounts")).scalar_one() == first.ledger_uid
        with engine.begin() as conn, pytest.raises(IntegrityError, match="immutable ledger identity"):
            conn.execute(text("UPDATE accounts SET ledger_uid = :uid WHERE id = 3"), {"uid": "e" * 32})
        with engine.begin() as conn, pytest.raises(IntegrityError, match="invalid ledger identity"):
            conn.execute(text("INSERT INTO accounts (name, code) VALUES ('old writer', 'no-identity')"))
    finally:
        engine.dispose()


def test_real_mcp_session_rejects_stale_selection_and_reads_new_selected_book(client, db):
    from tests.integration.test_mcp_page_book_context import isolated_session

    a = _new(client, "ledger-stdio-a")
    b = _new(client, "ledger-stdio-b")

    async def run():
        async with isolated_session(db) as call:
            context = await call("get_connection_context")
            scope = {"instance_id": context["identity"]["instance_id"]}
            selected = await call("set_current_account", account_id=a["id"], ledger_uid=a["ledger_uid"], **scope)
            assert selected["current_account"]["ledger_uid"] == a["ledger_uid"]
            removed = _retire(client, a)
            assert removed.status_code == 200, removed.text
            stale = await call("list_products")
            assert stale["error"]["code"] == ErrorCode.LEDGER_IDENTITY_MISMATCH.value
            missing = await call("set_current_account", account_id=b["id"], **scope)
            assert missing["error"]["code"] == ErrorCode.LEDGER_IDENTITY_MISMATCH.value
            selected = await call("set_current_account", account_id=b["id"], ledger_uid=b["ledger_uid"], **scope)
            assert selected["current_account"]["ledger_uid"] == b["ledger_uid"]
            assert (await call("list_products"))["products"] == []

    asyncio.run(run())


def test_numeric_only_client_cannot_read_or_approve_even_a_valid_card(client):
    book = _default(client)
    token = "synthetic-numeric-only-read-approval"
    summary = "synthetic current card detail"
    pending_command_store.put(PendingCommand(
        token=token, command_name="current test card", summary=summary,
        account_id=book["id"], operator="ai", payload={"_ledger_uid": book["ledger_uid"]},
    ))
    headers = {"X-Account-ID": str(book["id"])}
    for method, path in (
        ("GET", "/api/products"),
        ("GET", "/api/confirm/pending"),
        ("GET", f"/api/confirm/{token}/status"),
        ("POST", f"/api/confirm/{token}"),
    ):
        blocked = client.request(method, path, headers=headers, bind_ledger=False)
        _error(blocked)
        assert summary not in blocked.text
    assert not pending_command_store.get(token).approved
    valid = _scoped(client, "GET", f"/api/confirm/{token}/status", book)
    assert valid.status_code == 200
    assert valid.json()["status"] == "pending" and valid.json()["summary"] == summary
