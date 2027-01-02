"""实际业务授权入口配合合成凭据库；Windows系统保险库由独立真实进程测试。"""
from dataclasses import replace
from datetime import datetime, timedelta
import secrets

import pytest

from errors import BusinessError, ErrorCode
from ledger_authority import bind_mcp_ledger_authority, require_authorized_ledger
from mcp_server import account_context, tools
from models import McpDeviceGrant, UserToken
from services import mcp_access
from test_support.auth import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME
from tests.integration.test_ledger_identity import _headers, _new, _physical_snapshot


@pytest.fixture
def safe_fake_vault(monkeypatch):
    class FakeVaultError(Exception):
        pass

    data = {}

    def store(workspace, pairing, credential):
        assert (workspace, pairing) not in data
        data[workspace, pairing] = credential

    def load(workspace, pairing):
        try:
            return data[workspace, pairing]
        except KeyError:
            raise FakeVaultError from None

    def remove(workspace, pairing):
        data.pop((workspace, pairing), None)

    monkeypatch.setattr(mcp_access, "_vault", lambda: (FakeVaultError, store, load, remove))
    monkeypatch.setattr(account_context, "_device_access", None)
    monkeypatch.setattr(account_context, "_device_pairing", None)
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    monkeypatch.delenv("INVENTORY_MCP_PAIRING_ID", raising=False)
    monkeypatch.delenv("INVENTORY_MCP_ACCESS_TOKEN", raising=False)
    return data


def _login(client):
    accepted = client.post("/api/auth/login", json={
        "username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD,
    })
    assert accepted.status_code == 200, accepted.text
    return accepted.json()


def _at(client, book, session, method, path, *, generation=None, **kwargs):
    headers = {**_headers(book), "Authorization": "Bearer " + session["access_token"]}
    if generation is not None:
        headers["X-Ledger-Grant"] = generation
    return client.request(method, path, bind_ledger=False, headers=headers, **kwargs)


def _pending(client, book, session, mode="read"):
    created = _at(client, book, session, "POST", "/api/mcp-access", json={
        "client_name": "假账助手设备", "access": mode,
    })
    assert created.status_code == 200, created.text
    value = created.json()
    assert value["status"] == "pending"
    assert len(value["code"]) == 8
    assert "secret" not in value and "access_token" not in value
    return value


def _approve(client, book, session, pair):
    return _at(client, book, session, "POST", f"/api/mcp-access/{pair['pairing_id']}/approve",
               json={"code": pair["code"]})


def _select(monkeypatch, pair):
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", pair["pairing_id"])
    result = tools.get_connection_context({})
    assert [book["ledger_uid"] for book in result["accounts"]] == [pair["ledger_uid"]]
    instance = result["identity"]["instance_id"]
    latest = tools.set_current_account({"account_id": pair["account_id"], "ledger_uid": pair["ledger_uid"],
                                     "instance_id": instance})
    assert latest["current_account"]["id"] == pair["account_id"]
    return instance


def test_read_pairing_is_once_scoped_and_refreshes_then_logout_revokes(client, db, monkeypatch, safe_fake_vault):
    book = _new(client, "mcp-pair-authorized")
    another = _new(client, "mcp-pair-not-authorized")
    owner = _login(client)
    pair = _pending(client, book, owner)
    # Real HTTP public row/receipt on the selected ledger. The code and
    # expiry belong to the pending create response, never the listing.
    public = {key: pair[key] for key in ("pairing_id", "account_id", "ledger_uid",
                                         "client_name", "access", "status")}
    assert (public["account_id"], public["ledger_uid"], public["client_name"], public["access"]) == (
        book["id"], book["ledger_uid"], "假账助手设备", "read")
    assert set(pair) == set(public) | {"code", "expires_at"}
    assert len(pair["pairing_id"]) == 32 and int(pair["pairing_id"], 16) > 0
    assert isinstance(pair["code"], str) and len(pair["code"]) == 8 and pair["code"].isdigit()
    assert isinstance(pair["expires_at"], str) and datetime.fromisoformat(pair["expires_at"])
    pending_list = _at(client, book, owner, "GET", "/api/mcp-access")
    foreign_list = _at(client, another, owner, "GET", "/api/mcp-access")
    assert pending_list.status_code == foreign_list.status_code == 200
    assert pending_list.json() == {"items": [public]}
    assert foreign_list.json() == {"items": []}
    with pytest.raises(BusinessError) as absent:
        tools.get_connection_context({})
    assert absent.value.code == ErrorCode.AUTH_REQUIRED
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", pair["pairing_id"])
    with pytest.raises(BusinessError) as unapproved:
        tools.get_connection_context({})
    assert unapproved.value.code == ErrorCode.AUTH_TOKEN_INVALID
    assert unapproved.value.data["reason_code"] == "mcp_grant_invalid"
    assert unapproved.value.message == "外部助手授权未生效或已失效，请在桌面核对。"

    assert _approve(client, another, owner, pair).status_code == 422
    different_login = _login(client)
    assert _approve(client, book, different_login, pair).status_code == 422
    approved = _approve(client, book, owner, pair)
    assert approved.status_code == 200, approved.text
    assert "code" not in approved.json() and approved.json()["access"] == "read"
    expected_approved = {**public, "status": "approved", "launch_config": None}
    assert approved.json() == expected_approved
    actual_list = _at(client, book, owner, "GET", "/api/mcp-access")
    assert actual_list.status_code == 200 and actual_list.json() == {"items": [expected_approved]}
    assert _approve(client, book, owner, pair).status_code == 422
    instance = _select(monkeypatch, pair)
    assert tools.list_products({})["products"] == []
    with pytest.raises(BusinessError) as readonly:
        account_context.require_selected_authority(db, read_only=False)
    assert readonly.value.code == ErrorCode.ACCOUNT_ACCESS_DENIED
    assert readonly.value.data["reason_code"] == "mcp_read_only"
    assert readonly.value.message == "外部助手仅获准读取此账套。"
    with pytest.raises(BusinessError) as foreign:
        tools.set_current_account({"account_id": another["id"], "ledger_uid": another["ledger_uid"],
                                   "instance_id": instance})
    assert foreign.value.code == ErrorCode.ACCOUNT_NOT_FOUND

    first_access = account_context._device_access
    monkeypatch.setattr(account_context, "_device_access",
                        replace(first_access, expires_at=datetime.now() - timedelta(seconds=1)))
    assert tools.list_products({})["products"] == []
    renewed = account_context._device_access
    assert renewed.secret != first_access.secret
    wrong = bind_mcp_ledger_authority(book["id"], book["ledger_uid"], instance, first_access.secret,
                                    read_only=True, lifecycle_revision=book["lifecycle_revision"])
    with pytest.raises(BusinessError) as old_access:
        require_authorized_ledger(db, account_id=book["id"], authority=wrong)
    assert old_access.value.code == ErrorCode.AUTH_TOKEN_INVALID
    db.expire_all()
    stored = db.get(McpDeviceGrant, pair["pairing_id"])
    assert stored.code_hash is None and stored.access_hash != renewed.secret
    standard = _at(client, book, {"access_token": renewed.secret}, "GET", "/api/products")
    assert standard.status_code == 401

    signed_out = client.post("/api/auth/logout", headers={"Authorization": "Bearer " + owner["access_token"]})
    assert signed_out.status_code == 200
    with pytest.raises(BusinessError) as ended:
        tools.list_products({})
    assert ended.value.code == ErrorCode.AUTH_TOKEN_INVALID
    assert safe_fake_vault  # 真服务端已拒绝，即使本机还有受保护设备秘密。


def test_pairing_attempt_limit_and_governed_revocation(client, db, monkeypatch, safe_fake_vault):
    book = _new(client, "mcp-pair-attempts")
    owner = _login(client)
    abandoned = _pending(client, book, owner)
    incorrect = abandoned["code"]
    while incorrect == abandoned["code"]:
        incorrect = f"{secrets.randbelow(100_000_000):08d}"
    approve_url = f"/api/mcp-access/{abandoned['pairing_id']}/approve"
    for _ in range(mcp_access.MAX_ATTEMPTS):
        assert _at(client, book, owner, "POST", approve_url, json={"code": incorrect}).status_code == 422
    assert _approve(client, book, owner, abandoned).status_code == 422
    locked = db.get(McpDeviceGrant, abandoned["pairing_id"])
    assert locked.attempts == mcp_access.MAX_ATTEMPTS and locked.code_hash is None
    ended = {key: abandoned[key] for key in ("pairing_id", "account_id", "ledger_uid",
                                             "client_name", "access")}
    ended["status"] = "expired"
    expired_list = _at(client, book, owner, "GET", "/api/mcp-access")
    assert expired_list.status_code == 200
    assert expired_list.json() == {"items": [ended]}

    pair = _pending(client, book, owner, "read_write")
    active = _approve(client, book, owner, pair)
    assert active.status_code == 200
    _select(monkeypatch, pair)
    proof = account_context.require_selected_authority(db, read_only=False)
    verified = require_authorized_ledger(db, account_id=book["id"], authority=proof, check_write_intent=True)
    assert verified.session_kind == "mcp_device" and verified.session_uid == pair["pairing_id"]
    assert db.query(UserToken).filter_by(session_uid=verified.parent_session_uid).count() == 1
    revoked = client.request("DELETE", f"/api/mcp-access/{pair['pairing_id']}", bind_ledger=False,
                             headers={"Authorization": "Bearer " + owner["access_token"]})
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked" and revoked.json()["local_secret_removed"]
    assert pair["pairing_id"] not in {key[1] for key in safe_fake_vault}
    revoked_public = {key: pair[key] for key in ("pairing_id", "account_id", "ledger_uid",
                                                 "client_name", "access")}
    revoked_public["status"] = "revoked"
    listed = _at(client, book, owner, "GET", "/api/mcp-access")
    assert listed.status_code == 200
    actual = listed.json()
    assert set(actual) == {"items"} and len(actual["items"]) == 2
    assert {row["pairing_id"]: row for row in actual["items"]} == {
        ended["pairing_id"]: ended, revoked_public["pairing_id"]: revoked_public,
    }
    with pytest.raises(BusinessError) as denied:
        tools.list_products({})
    assert denied.value.code == ErrorCode.AUTH_TOKEN_INVALID


def test_list_public_grants_rejects_malformed_source_without_secret_disclosure(
        client, db, monkeypatch, safe_fake_vault, caplog):
    book = _new(client, "mcp-grants-public-contract")
    different = _new(client, "mcp-grants-public-foreign")
    owner = _login(client)
    pair = _pending(client, book, owner)
    public = {key: pair[key] for key in ("pairing_id", "account_id", "ledger_uid",
                                         "client_name", "access", "status")}
    actual = _at(client, book, owner, "GET", "/api/mcp-access")
    assert actual.status_code == 200 and actual.json() == {"items": [public]}
    foreign = _at(client, different, owner, "GET", "/api/mcp-access")
    assert foreign.status_code == 200 and foreign.json() == {"items": []}
    assert client.request("GET", "/api/mcp-access", bind_ledger=False,
                          headers={**_headers(book), "Authorization": "Bearer invalid-fixture-token"}).status_code == 401

    # Mutate only the returned source projection after real authorization and
    # actual grant lookup; never insert fake credentials into the database.
    actual_owner_grants = mcp_access.owner_grants
    marker = "SYNTHETIC-MCP-SECRET-MUST-NOT-LEAK"
    before = _physical_snapshot(db.get_bind())
    damaged = [{k: v for k, v in public.items() if k != key} for key in public]
    damaged += [{**public, key: value} for key, value in (
        ("pairing_id", 7), ("account_id", "1"), ("ledger_uid", None),
        ("client_name", []), ("access", True), ("status", "unexpected"),
        ("code", marker), ("device_secret", marker), ("access_token", marker),
        ("device_hash", marker), ("access_hash", marker), ("code_hash", marker),
        ("launch_config", None),
    )]
    damaged.extend((
        {**public, "status": "approved"},
        {**public, "status": "approved", "launch_config": {"secret": marker}},
    ))
    caplog.clear()
    for malformed in damaged:
        def corrupted_source(session, scope):
            assert actual_owner_grants(session, scope) == [public]
            return [malformed]

        with monkeypatch.context() as fault:
            fault.setattr(mcp_access, "owner_grants", corrupted_source)
            response = _at(client, book, owner, "GET", "/api/mcp-access")
            assert response.status_code == 409, response.text
            error = response.json()["error"]
            assert error["code"] == ErrorCode.DATA_INTEGRITY_ERROR.value
            assert error["data"]["reason_code"] == "mcp_public_grants_invalid"
            assert marker not in response.text
            assert marker not in caplog.text
        actual = _at(client, book, owner, "GET", "/api/mcp-access")
        assert actual.status_code == 200 and actual.json() == {"items": [public]}
        assert _physical_snapshot(db.get_bind()) == before


def test_member_regrant_cannot_reopen_previous_device_or_approved_card(client, db, monkeypatch, safe_fake_vault):
    from commands.confirmation import PendingCommand, pending_command_store
    from ledger_authority import bind_ledger_authority, require_authorized_ledger
    from test_support.auth import ensure_test_user
    from uuid import uuid4

    target = _new(client, "mcp-member-generation-b")
    other = _new(client, "mcp-member-generation-a")
    administrator = _login(client)
    password = "fake-permission-move-password"
    member = ensure_test_user(db, account_id=target["id"], username="t1-grant-cycle",
                              password=password, role="user")
    keep = f"/api/accounts/{other['id']}/members"
    assert _at(client, other, administrator, "POST", keep, json={"user_id": member.id}).status_code == 200
    login = client.post("/api/auth/login", json={"username": member.username, "password": password})
    assert login.status_code == 200
    session = login.json()
    pair = _pending(client, target, session, "read_write")
    assert _approve(client, target, session, pair).status_code == 200
    instance = _select(monkeypatch, pair)
    transport = bind_ledger_authority(target["id"], target["ledger_uid"], instance, session["access_token"])
    old = require_authorized_ledger(db, account_id=target["id"], authority=transport)
    remembered = replace(transport, membership_generation=old.membership_generation)

    card = uuid4().hex
    pending_command_store.put(PendingCommand(token=card, command_name="CreateNoInvoiceSaleWithReceipt",
       account_id=target["id"], summary="合成授权变更测试，禁止执行",
       payload={"_ledger_uid": old.ledger_uid, "_restore_epoch": old.restore_epoch,
                "_lifecycle_revision": old.lifecycle_revision, "_requestor_session_kind": old.session_kind,
                "_requestor_session_uid": old.session_uid, "_requestor_user_id": old.authenticated_user_id,
                "_requestor_membership_generation": old.membership_generation}))
    assert _at(client, target, administrator, "POST", "/api/confirm/" + card).status_code == 200

    member_path = f"/api/accounts/{target['id']}/members"
    revoked = _at(client, target, administrator, "DELETE", f"{member_path}/{member.id}")
    assert revoked.status_code == 200 and revoked.json()["default_account_moved"]
    assert _at(client, other, session, "GET", "/api/products").status_code == 200
    assert _at(client, target, session, "GET", "/api/products").status_code == 403
    granted = _at(client, target, administrator, "POST", member_path, json={"user_id": member.id})
    assert granted.status_code == 200, granted.text
    fresh = require_authorized_ledger(db, account_id=target["id"], authority=transport)
    assert fresh.membership_generation != old.membership_generation
    assert _at(client, target, session, "GET", "/api/products").status_code == 409
    assert _at(client, target, session, "GET", "/api/products", generation=old.membership_generation).status_code == 409
    assert _at(client, target, session, "GET", "/api/products", generation=fresh.membership_generation).status_code == 200
    with pytest.raises(BusinessError) as stale:
        require_authorized_ledger(db, account_id=target["id"], authority=remembered, check_write_intent=True)
    assert stale.value.code == ErrorCode.LEDGER_IDENTITY_MISMATCH
    with pytest.raises(BusinessError) as retired:
        tools.list_products({})
    assert retired.value.code == ErrorCode.AUTH_TOKEN_INVALID
    approved_history = pending_command_store.get(card)
    assert approved_history.approved and approved_history.approver_membership_generation
    assert _at(client, target, administrator, "GET",
               f"/api/confirm/{card}/status").json()["status"] == "not_found"
