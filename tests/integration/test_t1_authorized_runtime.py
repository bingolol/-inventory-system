"""T1 真HTTP的最小正常/拒绝入口回归：全部样本来自独立合成工作区。"""
import uuid

from test_support.auth import ensure_test_user, test_auth_headers as auth_headers
from tests.integration.test_ledger_identity import (
    _new, _scoped, _headers, _physical_snapshot, _expense_card, _sdk,
)


def _member_request(client, book, token, method, path, **kwargs):
    return client.request(method, path, headers={**_headers(book), **token}, bind_ledger=False, **kwargs)


def test_revoked_nondefault_member_token_no_longer_reads_or_writes(client, db):
    book = _new(client, "t1-revocable")
    member = ensure_test_user(db, username="t1-revocable-member", password="fake-test-member-password", role="user")
    token = auth_headers(db=db, username=member.username)
    member_url = f"/api/accounts/{book['id']}/members"
    granted = _scoped(client, "POST", member_url, book, json={"user_id": member.id})
    assert granted.status_code == 200, granted.text
    first = _member_request(client, book, token, "GET", "/api/products")
    assert first.status_code == 200, first.text
    assert first.json()["items"] == []
    revoked = _scoped(client, "DELETE", f"{member_url}/{member.id}", book)
    assert revoked.status_code == 200, revoked.text
    for method, payload in (("GET", {}), ("POST", {"json": {"name": "合成已撤权"}})):
        denied = _member_request(client, book, token, method, "/api/products", **payload)
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "ACCOUNT_ACCESS_DENIED"
    assert _scoped(client, "GET", "/api/products", book).json()["items"] == []


def test_disabled_then_archived_ledger_remains_readable_but_does_not_record(client):
    book = _new(client, "t1-archiveable")
    path = f"/api/accounts/{book['id']}/lifecycle"
    for new_state in ("disabled", "archived"):
        transition = _scoped(client, "POST", path, book, json={"state": new_state, "reason": "合成状态验收"})
        assert transition.status_code == 200, transition.text
        assert transition.json()["lifecycle_state"] == new_state
        book = transition.json()
        result = _scoped(client, "GET", "/api/products", book)
        assert result.status_code == 200, result.text
        save = _scoped(client, "POST", "/api/products", book, json={
            "name": "不能写入停用账", "sku": "t1-archive-synthetic", "unit": "件",
            "track_inventory": False, "purchase_price": 0, "sale_price": 5,
            "min_stock": 0, "initial_stock": 0,
        })
        assert save.status_code == 409, save.text
        assert save.json()["error"]["code"] == "LEDGER_READ_ONLY"
    assert _scoped(client, "GET", "/api/products", book).json()["items"] == []


def test_account_discovery_is_authenticated_without_borrowing_a_first_book(client):
    selection = client.get("/api/accounts")
    assert selection.status_code == 200, selection.text
    assert all(len(book["ledger_uid"]) == 32 for book in selection.json())
    denied = client.request("GET", "/api/products", bind_ledger=False,
                            headers={"X-Account-ID": "1"})
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"


def test_known_legacy_same_display_code_never_claims_financial_ledger(client, db):
    import models
    from models_finance import Ledger

    book = _new(client, "t1-legacy-hold")
    # 现行建账创建实际绑定的空总账；用真实正向读控证明同code合法新账可用。
    account = db.get(models.Account, book["id"])
    ledger = db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).one()
    assert ledger.code == book["code"] and account.gl_ownership_verified
    positive = _scoped(client, "GET", "/api/finance/journal/moves", book)
    assert positive.status_code == 200 and positive.json()["total"] == 0, positive.text

    # 在隔离副本模拟归属未核实的历史总账。
    # 不插入同code第二行制造违反唯一约束的虚假历史，也不改源库的合法绑定。
    original_engine = db.get_bind()
    original = _physical_snapshot(original_engine)
    db.load_history((ledger, {"name": "历史归属不明", "account_uid": None}),
                    (account, {"gl_ownership_verified": False}))
    legacy = db.query(Ledger).filter_by(code=book["code"]).one()
    assert legacy.account_uid is None
    assert db.get(models.Account, book["id"]).gl_ownership_verified is False
    # The copied source has real login records, but the fixture uses a new physical
    # session factory. Warm its actual workspace login before measuring denial effects.
    discovery = client.get("/api/accounts")
    assert discovery.status_code == 200, discovery.text
    before = _physical_snapshot(db.get_bind())
    denial = _scoped(client, "GET", "/api/finance/journal/moves", book)
    assert denial.status_code == 409, denial.text
    assert denial.json()["error"]["code"] == "LEDGER_OWNERSHIP_UNRESOLVED"
    denial_write = _scoped(client, "POST", "/api/expenses", book, json={
        "category": "办公用品", "functional_category": "管理费用", "expense_date": "2026-08-01",
        "amount": "58", "payment_method": "company", "payment_status": "unpaid",
        "description": "合成未核实旧总账不得记账",
    })
    assert denial_write.status_code == 409, denial_write.text
    assert denial_write.json()["error"]["code"] == "LEDGER_OWNERSHIP_UNRESOLVED"
    assert db.query(Ledger).filter_by(code=book["code"]).one().account_uid is None
    assert _physical_snapshot(db.get_bind()) == before
    assert _physical_snapshot(original_engine) == original


def test_new_general_ledger_persists_its_current_owner_after_actual_expense(client, db):
    from models_finance import AccountMove, Ledger
    book = _new(client, "t1-new-bound-gl")
    posted = _scoped(client, "POST", "/api/expenses", book, json={
        "category": "办公用品", "functional_category": "管理费用", "expense_date": "2026-08-01",
        "amount": "58", "payment_method": "company", "payment_status": "unpaid",
        "description": f"独立真账套绑定({uuid.uuid4().hex[:8]})",
    })
    assert posted.status_code == 200, posted.text
    bound = db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).one()
    assert db.query(AccountMove).filter_by(ledger_id=bound.id).count() == 1


def test_write_lock_refuses_after_account_changed_despite_earlier_valid_scope(client, db):
    """防御性检查：同一假的合法写从有效预检变停用，实际写锁必须重新拒绝。"""
    import pytest
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from database import _make_engine, _request_write_perm
    from errors import BusinessError, ErrorCode
    from ledger_authority import bind_ledger_authority, ledger_authority_scope, require_authorized_ledger
    from ledger_identity import ledger_write_scope

    book = _new(client, "t1-physical-write-state")
    instance_id = client.get("/api/health").json()["identity"]["instance_id"]
    access = auth_headers(db=db)["Authorization"][7:]
    proof = bind_ledger_authority(book["id"], book["ledger_uid"], instance_id, access)
    engine = _make_engine(str(db.get_bind().url))
    try:
        with Session(engine) as preflight:
            verified = require_authorized_ledger(preflight, account_id=book["id"], authority=proof,
                                                 check_write_intent=True)
            assert verified.ledger_uid == book["ledger_uid"]
        changed = _scoped(client, "POST", f"/api/accounts/{book['id']}/lifecycle", book,
                          json={"state": "disabled", "reason": "合成并发账套状态切换"})
        assert changed.status_code == 200, changed.text
        permission = _request_write_perm.set(True)
        try:
            with ledger_authority_scope(proof), ledger_write_scope((book["id"], book["ledger_uid"])):
                with engine.begin() as connection:
                    with pytest.raises(BusinessError) as denial:
                        connection.execute(text("UPDATE accounts SET name=:name WHERE id=:account"),
                                           {"name": "这条迟到合成修改必须被拒", "account": book["id"]})
                    assert denial.value.code is ErrorCode.LEDGER_READ_ONLY
        finally:
            _request_write_perm.reset(permission)
        books = client.get("/api/accounts").json()
        assert next(row for row in books if row["id"] == book["id"])["name"] == book["name"]
    finally:
        engine.dispose()


def test_reenable_requires_admin_confirmation_and_old_revision_cannot_be_written(client):
    book = _new(client, "t1-deliberate-reenable")
    lifecycle = f"/api/accounts/{book['id']}/lifecycle"
    disabled = _scoped(client, "POST", lifecycle, book,
                       json={"state": "disabled", "reason": "合成停用"})
    assert disabled.status_code == 200, disabled.text
    current_disabled = disabled.json()
    no_confirmation = _scoped(client, "POST", lifecycle, current_disabled,
                              json={"state": "active", "reason": "不是明确启用"})
    assert no_confirmation.status_code == 422 and no_confirmation.json()["error"]["code"] == "VALIDATION_ERROR"
    allowed = _scoped(client, "POST", lifecycle, current_disabled, json={
        "state": "active", "reason": "已独立确认恢复合成业务", "confirm_reenable": True,
    })
    assert allowed.status_code == 200, allowed.text
    current = allowed.json()
    assert current["lifecycle_revision"] == book["lifecycle_revision"] + 2
    post = {"name": "合成复启后商品", "sku": "ledger-reenable-item", "unit": "件",
            "track_inventory": False, "purchase_price": 0, "sale_price": 5,
            "min_stock": 0, "initial_stock": 0}
    for revision in (None, book["lifecycle_revision"], current["lifecycle_revision"]):
        headers = _headers(book)
        headers.pop("X-Ledger-Revision", None)
        if revision is not None:
            headers["X-Ledger-Revision"] = str(revision)
        result = client.request("POST", "/api/products", bind_ledger=False, headers=headers, json=post)
        assert result.status_code == (200 if revision == current["lifecycle_revision"] else 409), result.text


def test_earlier_approval_does_not_reopen_after_confirmed_reactivation(client, db):
    import time
    from commands.confirmation import PendingCommand, pending_command_store
    from ledger_authority import bind_ledger_authority, require_authorized_ledger

    book = _new(client, "t1-confirmation-version")
    identity = client.get("/api/health").json()["identity"]
    access = auth_headers(db=db)["Authorization"][7:]
    authority = bind_ledger_authority(book["id"], book["ledger_uid"], identity["instance_id"], access,
                                      lifecycle_revision=book["lifecycle_revision"])
    original = require_authorized_ledger(db, account_id=book["id"], authority=authority)
    token = uuid.uuid4().hex
    pending_command_store.put(PendingCommand(
        token=token, command_name="CreateNoInvoiceSaleWithReceipt", summary="合成只批准不执行",
        payload={"_ledger_uid": original.ledger_uid, "_restore_epoch": original.restore_epoch,
                 "_lifecycle_revision": original.lifecycle_revision, "_requestor_session_uid": original.session_uid,
                 "_requestor_user_id": original.authenticated_user_id,
                 "_requestor_membership_generation": original.membership_generation},
        account_id=book["id"], created_at=time.time(),
    ))
    status_path = f"/api/confirm/{token}/status"
    assert _scoped(client, "GET", status_path, book).json()["status"] == "pending"
    granted = _scoped(client, "POST", f"/api/confirm/{token}", book)
    assert granted.status_code == 200 and granted.json()["status"] == "approved", granted.text
    receipt = pending_command_store.get(token)
    replay = _scoped(client, "POST", f"/api/confirm/{token}", book)
    assert replay.status_code == 200 and replay.json() == granted.json(), replay.text
    same = pending_command_store.get(token)
    assert (same.approver_user_id, same.approver_session_uid, same.approved_at) == (
        receipt.approver_user_id, receipt.approver_session_uid, receipt.approved_at)
    change = f"/api/accounts/{book['id']}/lifecycle"
    stopped = _scoped(client, "POST", change, book, json={"state": "disabled", "reason": "合成停用"})
    assert stopped.status_code == 200, stopped.text
    reopened = _scoped(client, "POST", change, stopped.json(), json={
        "state": "active", "reason": "合成恢复", "confirm_reenable": True,
    })
    assert reopened.status_code == 200, reopened.text
    assert _scoped(client, "GET", status_path, reopened.json()).json()["status"] == "not_found"
    assert _scoped(client, "POST", f"/api/confirm/{token}", reopened.json()).status_code == 404


def test_real_selected_mcp_resource_and_pending_card_stop_on_requestor_revocation(client, db, monkeypatch):
    import asyncio
    import json
    from commands.confirmation import pending_command_store
    from models_finance import Ledger, LedgerAccount
    import models
    from mcp_server import account_context, server, tools

    book = _new(client, "t1-reads-with-real-scope")
    unrelated = _new(client, "t1-ungranted-resource-book")
    password = "fake-reader-verification-password"
    member = ensure_test_user(db, username="t1-legitimate-resource-member", password=password, role="user")
    member_endpoint = f"/api/accounts/{book['id']}/members"
    assert _scoped(client, "POST", member_endpoint, book, json={"user_id": member.id}).status_code == 200
    login = client.post("/api/auth/login", json={"username": member.username, "password": password})
    assert login.status_code == 200, login.text
    credential = login.json()["access_token"]
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", credential)
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    ctx = tools.get_connection_context({})
    discovered = {row["id"] for row in ctx["accounts"]}
    assert book["id"] in discovered and unrelated["id"] not in discovered
    selected = tools.set_current_account({"instance_id": ctx["identity"]["instance_id"],
        "account_id": book["id"], "ledger_uid": book["ledger_uid"]})
    assert selected["current_account"]["id"] == book["id"]

    resource_uri = "accounting://ledger/accounts"
    # 现行建账已显式建立总账及真实科目；比对所选永久UID对应的实际科目，
    # 不能把无法访问或错误空查询当作旧口径的成功。
    ledger = db.query(Ledger).filter_by(account_uid=book["ledger_uid"]).one()
    foreign_ledger = db.query(Ledger).filter_by(account_uid=unrelated["ledger_uid"]).one()
    assert ledger.id != foreign_ledger.id and ledger.code != foreign_ledger.code
    rows = db.query(LedgerAccount).filter_by(ledger_id=ledger.id, is_active=True).order_by(LedgerAccount.code).all()
    assert rows and {"1002", "2202", "6601"} <= {row.code for row in rows}
    expected = {"account_id": book["id"], "ledger_code": ledger.code, "accounts": [
        {"code": row.code, "name": row.name, "account_type": row.account_type,
         "is_leaf": row.is_leaf, "parent_id": row.parent_id}
        for row in rows
    ]}
    before_read = _physical_snapshot(db.get_bind())
    assert json.loads(asyncio.run(server.read_resource(resource_uri))) == expected
    assert tools.read_accounting_resource({"uri": resource_uri})["resource"] == expected
    assert _physical_snapshot(db.get_bind()) == before_read

    expense_id, card, summary = _expense_card(client, db, book, "成员实际申请红冲而未批准")
    original_card = pending_command_store.get(card)
    assert original_card.payload["_requestor_user_id"] == member.id
    assert not original_card.approved and summary == original_card.summary
    assert [row["confirm_token"] for row in tools.get_pending_confirmations({})["pending"]] == [card]
    assert [row["confirm_token"] for row in _scoped(client, "GET", "/api/confirm/pending", book).json()["pending"]] == [card]
    revoked = _scoped(client, "DELETE", f"{member_endpoint}/{member.id}", book)
    assert revoked.status_code == 200, revoked.text
    before = _physical_snapshot(db.get_bind())
    refused = json.loads(asyncio.run(server.read_resource(resource_uri)))
    assert refused["error"]["code"] == "ACCOUNT_ACCESS_DENIED"
    assert "accounts" not in refused and "ledger_code" not in refused
    for name, arguments in (("get_pending_confirmations", {}),
                             ("reverse_expense", {"expense_id": expense_id, "confirm_token": card})):
        rejected, result = _sdk(name, arguments)
        assert rejected and result["error"]["code"] == "ACCOUNT_ACCESS_DENIED"
        assert summary not in json.dumps(result, ensure_ascii=False)
        assert _physical_snapshot(db.get_bind()) == before
    assert _scoped(client, "GET", "/api/confirm/pending", book).json()["pending"] == []
    denied = _scoped(client, "POST", f"/api/confirm/{card}", book)
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "ORDER_NOT_FOUND", denied.text
    assert summary not in denied.text
    retained = pending_command_store.get(card)
    assert retained is not None and not retained.approved and retained.payload == original_card.payload
    assert _physical_snapshot(db.get_bind()) == before
    db.expire_all()
    assert not db.get(models.Expense, expense_id).is_reversed


def test_private_page_context_follows_actual_login_but_never_switches_mcp(client, db, monkeypatch):
    from sqlalchemy import inspect
    from models import UserViewContext
    from mcp_server import account_context, tools

    first = _new(client, "t1-context-selected-a")
    shown = _new(client, "t1-context-visible-b")
    password = "fake-context-user-password"
    viewer = ensure_test_user(db, account_id=first["id"], username="t1-active-viewer",
                              password=password, role="user")
    replacement = ensure_test_user(db, account_id=shown["id"], username="t1-other-viewer",
                                   password=password, role="user")
    membership = f"/api/accounts/{shown['id']}/members"
    assert _scoped(client, "POST", membership, shown, json={"user_id": viewer.id}).status_code == 200

    def login(name):
        response = client.post("/api/auth/login", json={"username": name, "password": password})
        assert response.status_code == 200, response.text
        return response.json()

    def token(session):
        return {"Authorization": "Bearer " + session["access_token"]}

    def mcp(session):
        monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", session["access_token"])
        monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")

    original = login(viewer.username)
    mcp(original)
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    ctx = tools.get_connection_context({})
    tools.set_current_account({"account_id": first["id"], "instance_id": ctx["identity"]["instance_id"],
                               "ledger_uid": first["ledger_uid"]})
    original_shape = set(inspect(db.connection()).get_table_names())
    assert tools.get_ui_context({})["available"] is False
    assert set(inspect(db.connection()).get_table_names()) == original_shape

    visible_page = {"account_id": shown["id"], "page_title": "合成报表", "period": "2026-08", "route": "/reports"}
    saved = _member_request(client, shown, token(original), "POST", "/api/ui-context", json=visible_page)
    assert saved.status_code == 200, saved.text
    assert saved.json()["context"]["account_id"] == shown["id"]
    both = tools.get_ui_context({})
    assert both["available"] and both["account_id"] == shown["id"]
    assert both["mcp_account_id"] == first["id"] and both["account_alignment"] == "different"
    assert both["period"] == "2026-08"
    assert tools.get_connection_context({})["current_account"]["id"] == first["id"]
    assert _member_request(client, first, token(original), "GET", "/api/ui-context").json()["available"] is False

    refreshed = client.post("/api/auth/refresh", json={"refresh_token": original["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text
    latest = refreshed.json()
    mcp(latest)
    assert tools.get_ui_context({})["account_id"] == shown["id"]

    other = login(replacement.username)
    mcp(other)
    assert tools.get_ui_context({})["available"] is False
    assert _member_request(client, shown, token(other), "GET", "/api/ui-context").json()["available"] is False
    new_same_name = login(viewer.username)
    mcp(new_same_name)
    assert tools.get_ui_context({})["available"] is False
    assert _member_request(client, shown, token(new_same_name), "GET", "/api/ui-context").json()["available"] is False

    # 另一真实登录也写自己的提示，必须不被撤销原成员或原会话注销误删。
    other_page = {**visible_page, "page_title": "另一登录私有页面", "period": "2026-07"}
    keep = _member_request(client, shown, token(other), "POST", "/api/ui-context", json=other_page)
    assert keep.status_code == 200 and keep.json()["context"]["page_title"] == other_page["page_title"]
    db.expire_all()
    assert {(row.authenticated_user_id, row.viewed_account_id, row.page_title)
            for row in db.query(UserViewContext).all()} == {
        (viewer.id, shown["id"], visible_page["page_title"]),
        (replacement.id, shown["id"], other_page["page_title"]),
    }

    mcp(latest)
    assert tools.get_ui_context({})["page_title"] == visible_page["page_title"]
    revoked = _scoped(client, "DELETE", f"{membership}/{viewer.id}", shown)
    assert revoked.status_code == 200, revoked.text
    before_read = _physical_snapshot(db.get_bind())
    after = tools.get_ui_context({})
    assert not after["available"] and after["mcp_account_id"] == first["id"]
    assert "account_id" not in after and "period" not in after and "route" not in after
    assert _physical_snapshot(db.get_bind()) == before_read
    db.expire_all()
    # 当前撤权事务主动清除确切原成员、原账套的私有上下文，只留合法另一用户。
    remaining = db.query(UserViewContext).one()
    assert (remaining.authenticated_user_id, remaining.viewed_account_id, remaining.ledger_uid) == (
        replacement.id, shown["id"], shown["ledger_uid"])
    assert remaining.page_title == other_page["page_title"]
    actual_other = _member_request(client, shown, token(other), "GET", "/api/ui-context")
    assert actual_other.status_code == 200 and actual_other.json()["available"], actual_other.text
    assert actual_other.json()["page_title"] == other_page["page_title"]

    # 原成员仍有 first 权限；重新报告合法页面后，真实注销仍应精准清它，不影响另一登录。
    first_page = {**visible_page, "account_id": first["id"], "route": "/expenses", "page_title": "仍授权账套"}
    saved_again = _member_request(client, first, token(latest), "POST", "/api/ui-context", json=first_page)
    assert saved_again.status_code == 200 and saved_again.json()["context"]["page_title"] == first_page["page_title"]
    assert tools.get_ui_context({})["account_id"] == first["id"]
    assert db.query(UserViewContext).count() == 2
    logged_out = client.post("/api/auth/logout", headers=token(latest))
    assert logged_out.status_code == 200, logged_out.text
    db.expire_all()
    assert db.query(UserViewContext).one().authenticated_user_id == replacement.id
    actual_other = _member_request(client, shown, token(other), "GET", "/api/ui-context")
    assert actual_other.status_code == 200 and actual_other.json()["available"], actual_other.text
    assert actual_other.json()["page_title"] == other_page["page_title"]
    other_logout = client.post("/api/auth/logout", headers=token(other))
    assert other_logout.status_code == 200, other_logout.text
    assert db.query(UserViewContext).count() == 0
