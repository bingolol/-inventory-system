"""账本身份在真实 HTTP / MCP 和 SQLite 迁移上的合成回归。"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
import time
from decimal import Decimal

import anyio
import pytest
from fastapi import Request
from sqlalchemy import MetaData, create_engine, inspect, text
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
from models_finance import AccountMove, Ledger
from test_support.auth import test_auth_headers as authenticated_test_headers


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



def _physical_snapshot(engine, *, omit=()):
    """只读该合成物理库全表（含 ORM 外待确认卡），不依赖接口自己的回显。"""
    with engine.connect() as conn:
        metadata = MetaData()
        metadata.reflect(bind=conn)
        return tuple(
            (table.name, tuple(tuple(row) for row in conn.execute(
                table.select().order_by(*(list(table.primary_key.columns) or list(table.columns))))))
            for table in sorted(metadata.tables.values(), key=lambda value: value.name)
            if table.name not in omit
        )


def _mcp_auth(db, monkeypatch):
    """必须是实际已登录的合成管理员：本用例有意验证其两个真实授权账套的切换。"""
    credential = authenticated_test_headers(db=db)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", credential["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    discovered = tools.get_connection_context({})
    assert discovered["current_account"] is None
    return discovered


def _sdk(name, arguments):
    from mcp_server import server
    result = asyncio.run(server.call_tool(name, dict(arguments)))
    blocks = result if isinstance(result, list) else result.content
    return bool(getattr(result, "isError", False)), json.loads(blocks[0].text)


def _expense_card(client, db, book, description):
    """通过真实不可逆命令申请、持久保存待确认卡；禁止合成有效身份字段。"""
    from commands import confirmation

    created = _scoped(client, "POST", "/api/expenses", book, json={
        "category": "办公用品", "functional_category": "管理费用", "expense_date": "2026-08-01",
        "amount": "58.00", "payment_method": "company", "payment_status": "unpaid",
        "description": description,
    })
    assert created.status_code == 200, created.text
    expense_id = created.json()["entity_id"]
    assert db.get(models.Expense, expense_id).account_id == book["id"]
    before = _physical_snapshot(db.get_bind(), omit=("pending_command_confirms",))

    switch = confirmation._auto_confirm.set(False)
    try:
        error, pending = _sdk("reverse_expense", {"expense_id": expense_id})
    finally:
        confirmation._auto_confirm.reset(switch)
    assert not error and pending["status"] == "pending_confirmation", pending
    token, summary = pending["confirm_token"], pending["summary"]
    assert token and summary and description in summary
    record = pending_command_store.get(token)
    assert record is not None and not record.approved and record.account_id == book["id"]
    assert record.payload["_ledger_uid"] == book["ledger_uid"]
    assert record.payload["_lifecycle_revision"] == book["lifecycle_revision"]
    assert record.payload["_restore_epoch"] == get_runtime_identity()["restore_epoch"]
    assert len(record.payload["_requestor_session_uid"]) == 32
    assert record.payload["_requestor_user_id"] > 0
    assert record.payload["_requestor_membership_generation"]
    assert _physical_snapshot(db.get_bind(), omit=("pending_command_confirms",)) == before
    db.expire_all()
    assert not db.get(models.Expense, expense_id).is_reversed
    return expense_id, token, summary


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
    # 但任何一条分支生成的账本身份都不可跨分支写入。这只验证永久UID独立于数字号。
    _default(client)
    snapshot = tmp_path / "branch-before-account.db"
    source_engine = db.get_bind()
    with closing(sqlite3.connect(source_engine.url.database)) as source, closing(sqlite3.connect(snapshot)) as restored:
        source.backup(restored)
    original = _new(client, "original-branch")
    source_before = _physical_snapshot(source_engine)

    # 复制真实已提交数据后，仍用实际应用引擎及会话，保留DML观察、授权、事务约束。
    restore_engine = database._make_engine(f"sqlite:///{snapshot}")
    try:
        database.verify_schema_matches_models(restore_engine)
        restored_session = sessionmaker(bind=restore_engine, class_=database.SecureSession, autoflush=False)
        with monkeypatch.context() as isolated:
            isolated.setattr(database, "_engine", restore_engine)
            isolated.setattr(database, "SessionLocal", restored_session)
            replacement = _new(client, "restored-branch")
            assert replacement["id"] == original["id"]
            assert replacement["ledger_uid"] != original["ledger_uid"]
            before = _physical_snapshot(restore_engine)
            update = {"name": "must never transfer from original branch"}
            _error(_scoped(client, "PUT", f"/api/accounts/{original['id']}", original, json=update))
            _error(_scoped(client, "GET", "/api/expenses", original))
            _error(client.request("GET", "/api/expenses", bind_ledger=False,
                                  headers={"X-Account-ID": str(original["id"])}))
            expense = {
                "category": "办公用品", "functional_category": "管理费用",
                "expense_date": "2026-08-01", "amount": "58", "payment_method": "company",
                "payment_status": "unpaid", "description": "合成同数字号隔离",
            }
            _error(_scoped(client, "POST", "/api/expenses", original, json=expense))
            assert _physical_snapshot(restore_engine) == before
            restored_book = next(book for book in client.get("/api/accounts").json()
                                 if book["id"] == replacement["id"])
            assert restored_book["name"] == "restored-branch"
            assert restored_book["ledger_uid"] == replacement["ledger_uid"]
            resp = _scoped(client, "PUT", f"/api/accounts/{replacement['id']}", replacement,
                           json={"name": "legitimate edit"})
            assert resp.status_code == 200, resp.text
            posted = _scoped(client, "POST", "/api/expenses", replacement, json=expense)
            assert posted.status_code == 200, posted.text
            with restored_session() as check:
                ledger = check.query(Ledger).filter_by(account_uid=replacement["ledger_uid"]).one()
                row = check.query(models.Expense).one()
                assert row.account_id == replacement["id"] and row.amount_l1 == Decimal("58")
                voucher = check.query(AccountMove).filter_by(source_type="expense", source_id=row.id).one()
                assert voucher.ledger_id == ledger.id
        # Source branch was never edited by either a rejected or successful operation on its copy.
        assert _physical_snapshot(source_engine) == source_before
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


def test_mcp_keeps_selection_and_legacy_confirmation_cannot_be_rebound(client, db, monkeypatch):
    a, b = _default(client), _new(client, "ledger-mcp-b")
    context = _mcp_auth(db, monkeypatch)
    identity = context["identity"]["instance_id"]
    accounts = context["accounts"]
    assert {row["ledger_uid"] for row in accounts} == {a["ledger_uid"], b["ledger_uid"]}
    args = {"account_id": a["id"], "instance_id": identity, "ledger_uid": a["ledger_uid"]}
    assert tools.set_current_account(args)["current_account"]["ledger_uid"] == a["ledger_uid"]
    before = _physical_snapshot(db.get_bind())
    with pytest.raises(BusinessError) as missing:
        tools.set_current_account({**args, "account_id": b["id"], "ledger_uid": None})
    assert missing.value.code == ErrorCode.LEDGER_IDENTITY_MISMATCH
    with pytest.raises(BusinessError) as wrong:
        tools.set_current_account({**args, "account_id": b["id"]})
    assert wrong.value.code == ErrorCode.LEDGER_IDENTITY_MISMATCH
    assert account_context.require_account_id() == a["id"]
    assert _physical_snapshot(db.get_bind()) == before

    # 故意模拟旧历史只有数字编号的已批准卡；真实当前卡必须走实际命令入口。
    pending_command_store.put(PendingCommand(
        token="legacy-number-only", command_name="old test card", summary="old approval",
        account_id=a["id"], operator="ai", payload={}, approved_at=time.time(),
    ))
    expense_id, held, summary = _expense_card(client, db, a, "合成正确原次确认")
    before = _physical_snapshot(db.get_bind())
    seen = _scoped(client, "GET", "/api/confirm/pending", a).json()["pending"]
    assert [item["confirm_token"] for item in seen] == [held]
    assert _scoped(client, "GET", "/api/confirm/pending", b).json()["pending"] == []
    for book, token in ((a, "legacy-number-only"), (b, held)):
        denied = _scoped(client, "POST", f"/api/confirm/{token}", book)
        _error(denied, ErrorCode.ORDER_NOT_FOUND, 404)
        assert summary not in denied.text
        assert _physical_snapshot(db.get_bind()) == before
    assert pending_command_store.get(held).approved is False

    business = _physical_snapshot(db.get_bind(), omit=("pending_command_confirms",))
    approved = _scoped(client, "POST", f"/api/confirm/{held}", a)
    assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
    approved_card = pending_command_store.get(held)
    assert approved_card.approved and approved_card.approver_user_id > 0
    assert len(approved_card.approver_session_uid) == 32
    assert tools.get_pending_confirmations({})["pending"][0]["approved"] is True
    assert _physical_snapshot(db.get_bind(), omit=("pending_command_confirms",)) == business
    db.expire_all()
    assert not db.get(models.Expense, expense_id).is_reversed

    # 同一管理员虽有两个账本权限，有效卡也不能跨另一个账本消费。
    assert tools.set_current_account({**args, "account_id": b["id"], "ledger_uid": b["ledger_uid"]})["ok"]
    after_approval = _physical_snapshot(db.get_bind())
    denied, result = _sdk("reverse_expense", {"expense_id": expense_id, "confirm_token": held})
    assert denied and result["error"]["code"] == ErrorCode.EXPENSE_NOT_FOUND.value
    assert _physical_snapshot(db.get_bind()) == after_approval
    assert tools.set_current_account(args)["ok"]

    from commands import confirmation
    switch = confirmation._auto_confirm.set(False)
    try:
        denied, result = _sdk("reverse_expense", {"expense_id": expense_id, "confirm_token": held})
    finally:
        confirmation._auto_confirm.reset(switch)
    assert not denied and result["ok"], result
    assert pending_command_store.get(held) is None
    db.expire_all()
    assert db.get(models.Expense, expense_id).is_reversed
    ledger = db.query(Ledger).filter_by(account_uid=a["ledger_uid"]).one()
    # The original and reversal deliberately share the real business source key;
    # distinguish exact original/reversal by their actual persisted roles.
    vouchers = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="expense", source_id=expense_id)
    assert vouchers.count() == 2
    voucher = vouchers.filter_by(is_reversal=False).one()
    reversal = vouchers.filter_by(is_reversal=True, reversed_entry_id=voucher.id).one()
    assert reversal.state == voucher.state == "posted"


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


def test_real_mcp_session_rejects_stale_selection_and_reads_new_selected_book(client, db, tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    from test_support.mcp_stdio import isolated_mcp_parameters

    a = _new(client, "ledger-stdio-a")
    b = _new(client, "ledger-stdio-b")
    credential = authenticated_test_headers(db=db)
    params = isolated_mcp_parameters(db, credential, tmp_path)

    async def run():
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()

                async def call(operation, **arguments):
                    reply = await session.call_tool(operation, arguments)
                    return json.loads(reply.content[0].text)

                context = await call("get_connection_context")
                assert context["current_account"] is None
                scope = {"instance_id": context["identity"]["instance_id"]}
                assert {row["ledger_uid"] for row in context["accounts"]} >= {a["ledger_uid"], b["ledger_uid"]}
                selected = await call("set_current_account", account_id=a["id"], ledger_uid=a["ledger_uid"], **scope)
                assert selected["current_account"]["ledger_uid"] == a["ledger_uid"]
                removed = _retire(client, a)
                assert removed.status_code == 200, removed.text
                before = _physical_snapshot(db.get_bind())
                stale = await call("list_products")
                assert stale["error"]["code"] == ErrorCode.LEDGER_IDENTITY_MISMATCH.value
                missing = await call("set_current_account", account_id=b["id"], **scope)
                assert missing["error"]["code"] == ErrorCode.LEDGER_IDENTITY_MISMATCH.value
                assert _physical_snapshot(db.get_bind()) == before
                selected = await call("set_current_account", account_id=b["id"], ledger_uid=b["ledger_uid"], **scope)
                assert selected["current_account"]["ledger_uid"] == b["ledger_uid"]
                assert (await call("list_products"))["products"] == []
                assert _physical_snapshot(db.get_bind()) == before
                opened = await call("add_product", name="合成切账后商品", sku="LEDGER-STDIO-ACTUAL",
                                    category="服务", unit="次", track_inventory=False)
                assert opened["ok"], opened
                product_id = opened["product"]["id"]
                db.expire_all()
                assert db.get(models.Product, product_id).account_id == b["id"]
                assert db.query(models.Product).filter_by(account_id=a["id"]).count() == 0

    asyncio.run(run())


def test_numeric_only_client_cannot_read_or_approve_even_a_valid_card(client, db, monkeypatch):
    book = _default(client)
    context = _mcp_auth(db, monkeypatch)
    selected = tools.set_current_account({
        "account_id": book["id"], "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })
    assert selected["current_account"]["ledger_uid"] == book["ledger_uid"]
    expense_id, token, summary = _expense_card(client, db, book, "合成数字号无法批准的当前费用")
    before = _physical_snapshot(db.get_bind())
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
        assert _physical_snapshot(db.get_bind()) == before
    assert not pending_command_store.get(token).approved
    valid = _scoped(client, "GET", f"/api/confirm/{token}/status", book)
    assert valid.status_code == 200
    assert valid.json()["status"] == "pending" and valid.json()["summary"] == summary
    assert _physical_snapshot(db.get_bind()) == before
    db.expire_all()
    assert not db.get(models.Expense, expense_id).is_reversed


@pytest.mark.parametrize("form", ("plus", "leading_zero", "decimal"))
@pytest.mark.parametrize("selected", ("first", "second"))
def test_account_route_requires_canonical_ledger_id(client, db, form, selected):
    first = _new(client, "路径甲")
    second = _new(client, "路径乙")
    account_id = second["id"]
    variants = {"plus": f"+{account_id}", "leading_zero": f"0{account_id}",
                "decimal": f"{account_id}.0"}
    selected_book = first if selected == "first" else second
    path = f"/api/accounts/{account_id}/taxpayer-identities"
    actual = _scoped(client, "GET", path, second)
    assert actual.status_code == 200, actual.text
    _error(_scoped(client, "GET", path, first))
    before = _physical_snapshot(db.get_bind())
    response = _scoped(client, "GET",
        f"/api/accounts/{variants[form]}/taxpayer-identities", selected_book)
    _error(response)
    assert _physical_snapshot(db.get_bind()) == before


def test_ordinary_approved_card_is_consumed_once_under_concurrent_authority(client, db, monkeypatch):
    """Two real authenticated requests may not leave the approval gate with the same card."""
    from threading import Barrier
    from helpers import guarded_test_engine

    from commands.base import _assert_confirmed
    from commands.cash_commands import ReverseExpense
    from commands.confirmation import ConfirmationRequired, declaration_for
    from ledger_authority import ledger_authority_scope

    book = _new(client, "ordinary-approval-race")
    context = _mcp_auth(db, monkeypatch)
    tools.set_current_account({"instance_id": context["identity"]["instance_id"],
                               "account_id": book["id"], "ledger_uid": book["ledger_uid"]})
    expense_id, token, _ = _expense_card(client, db, book, "合成普通审批并发")
    approved = _scoped(client, "POST", f"/api/confirm/{token}", book)
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert pending_command_store.get(token).approved
    engine = guarded_test_engine(db)
    before = _physical_snapshot(engine, omit=("pending_command_confirms",))

    start = Barrier(2)
    old_read_race = Barrier(2)
    original_get = pending_command_store.get

    def rendezvous_get(presented, *, connection=None):
        record = original_get(presented, connection=connection)
        # Force the original unlocked read/delete interleaving without
        # intercepting or blocking the corrected in-transaction lookup.
        if presented == token and connection is None:
            old_read_race.wait(timeout=15)
        return record

    monkeypatch.setattr(pending_command_store, "get", rendezvous_get)

    def gate():
        with database.SessionLocal() as session:
            assert session.get_bind() is engine
            authority = account_context.require_selected_authority(session, book["id"])
            with ledger_authority_scope(authority):
                command = ReverseExpense(account_id=book["id"], operator="ai",
                                         expense_id=expense_id, confirm_token=token)
                start.wait(timeout=15)
                try:
                    _assert_confirmed(command, session, declaration_for(command))
                except ConfirmationRequired as pending:
                    return "pending", pending.token
                return "consumed", token

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(gate) for _ in range(2)]
        outcomes = [future.result(timeout=30) for future in futures]
    monkeypatch.setattr(pending_command_store, "get", original_get)

    assert sorted(state for state, _ in outcomes) == ["consumed", "pending"]
    renewed = next(card for state, card in outcomes if state == "pending")
    assert renewed != token
    assert pending_command_store.get(token) is None
    assert not pending_command_store.get(renewed).approved
    # This test stopped at the actual approval gate, as if the winning process
    # failed before beginning its business transaction. Nothing was posted.
    assert _physical_snapshot(engine, omit=("pending_command_confirms",)) == before
    assert not db.get(models.Expense, expense_id).is_reversed

    from commands import confirmation
    reset = confirmation._auto_confirm.set(False)
    try:
        unapproved, waiting = _sdk("reverse_expense", {"expense_id": expense_id, "confirm_token": renewed})
        assert not unapproved and waiting["status"] == "pending_confirmation"
        assert waiting["confirm_token"] == renewed
        assert _physical_snapshot(engine, omit=("pending_command_confirms",)) == before
        approved = _scoped(client, "POST", f"/api/confirm/{renewed}", book)
        assert approved.status_code == 200
        failed, done = _sdk("reverse_expense", {"expense_id": expense_id, "confirm_token": renewed})
        assert not failed and done["ok"], done
    finally:
        confirmation._auto_confirm.reset(reset)
    db.expire_all()
    assert db.get(models.Expense, expense_id).is_reversed
    assert pending_command_store.get(renewed) is None


def test_ordinary_approval_rejects_revoked_approver_and_preserves_original_card(client, db, monkeypatch):
    from commands import confirmation
    from helpers import guarded_test_engine
    from test_support.auth import ensure_test_user

    book = _new(client, "ordinary-approval-revoked")
    context = _mcp_auth(db, monkeypatch)
    tools.set_current_account({"instance_id": context["identity"]["instance_id"],
                               "account_id": book["id"], "ledger_uid": book["ledger_uid"]})
    expense_id, token, _ = _expense_card(client, db, book, "合成独立批准会话撤销")
    approver = ensure_test_user(db, username="ordinary-approval-reviewer",
                                password="fake-test-reviewer-password", role="admin")
    approver_headers = authenticated_test_headers(db=db, username=approver.username)
    response = client.request("POST", f"/api/confirm/{token}", bind_ledger=False,
                              headers={**_headers(book), **approver_headers})
    assert response.status_code == 200 and response.json()["status"] == "approved", response.text
    stored = pending_command_store.get(token)
    assert stored.approved and stored.approver_user_id == approver.id
    assert stored.payload["_requestor_user_id"] != approver.id
    logout = client.request("POST", "/api/auth/logout", bind_ledger=False, headers=approver_headers)
    assert logout.status_code == 200, logout.text

    engine = guarded_test_engine(db)
    before = _physical_snapshot(engine)
    reset = confirmation._auto_confirm.set(False)
    try:
        failed, refused = _sdk("reverse_expense", {"expense_id": expense_id, "confirm_token": token})
        assert failed and refused["error"]["code"] == "CONFIRMATION_CARD_MISMATCH", refused
    finally:
        confirmation._auto_confirm.reset(reset)
    assert _physical_snapshot(engine) == before
    db.expire_all()
    assert not db.get(models.Expense, expense_id).is_reversed
    assert pending_command_store.get(token) == stored
