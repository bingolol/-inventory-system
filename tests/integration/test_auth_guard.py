"""B2 全局认证边界：401/403 负向用例与账本可见性。

AUTH_GUARD_ENABLED 默认关闭；本类每个用例打开开关，另有一条验证默认关闭不拦截。
"""
import uuid

import pytest

import database
import models
from main import app
from test_support.auth import ensure_test_user, issue_test_token
from test_support.http_client import IsolatedTestClient

BOOTSTRAP_BODY = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}


@pytest.fixture(autouse=True)
def _guard_on(monkeypatch):
    monkeypatch.setenv("AUTH_GUARD_ENABLED", "1")


@pytest.fixture
def member(db):
    user = ensure_test_user(db, username="guard-member", password="guard-pass-1", role="user")
    token = issue_test_token(db, user)
    return user, {"Authorization": f"Bearer {token}",
                  "X-Account-ID": str(user.account_id)}


@pytest.fixture
def other_account(db):
    database.set_maintenance_mode(True)
    try:
        account = models.Account(
            name="另一账本", type="company", code=f"guard-{uuid.uuid4().hex[:8]}",
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
        db.add(account)
        db.commit()
        db.refresh(account)
    finally:
        database.set_maintenance_mode(False)
    return account


def _code(response):
    return response.json()["error"]["code"]


class TestAuthGuard:
    def test_missing_token_401(self):
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.get("/api/products")
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_REQUIRED"

    def test_fake_token_401(self, client):
        resp = client.get("/api/products", headers={"Authorization": "Bearer fake-token"})
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_TOKEN_INVALID"

    def test_cross_account_403(self, client, member, other_account):
        _, headers = member
        headers = {**headers, "X-Account-ID": str(other_account.id)}
        resp = client.get("/api/products", headers=headers)
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "ACCOUNT_ACCESS_DENIED"

    def test_non_admin_create_account_403(self, client, member):
        _, headers = member
        resp = client.post("/api/accounts", headers=headers, json={})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "ADMIN_REQUIRED"

    def test_account_list_filtered_by_membership(self, client, member, other_account):
        user, headers = member
        resp = client.get("/api/accounts", headers=headers)
        assert resp.status_code == 200, resp.text
        assert [row["id"] for row in resp.json()] == [user.account_id]

        admin = client.get("/api/accounts")
        assert admin.status_code == 200, admin.text
        assert {row["id"] for row in admin.json()} >= {user.account_id, other_account.id}

    def test_member_own_account_allowed(self, client, member):
        _, headers = member
        resp = client.get("/api/products", headers=headers)
        assert resp.status_code == 200, resp.text

        admin = client.get("/api/products", headers={"X-Account-ID": "999"})
        assert admin.status_code == 200, admin.text

    def test_bootstrap_blocked_when_users_exist(self, client, member):
        resp = client.post("/api/bootstrap/init", json=BOOTSTRAP_BODY)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "系统已初始化，bootstrap/init 仅限空库调用"

    def test_public_paths_without_token(self):
        with IsolatedTestClient(app, token_provider=False) as raw:
            assert raw.get("/api/health").status_code == 200
            assert raw.get("/api/enums").status_code == 200

    def test_non_admin_update_account_403(self, client, member):
        user, headers = member
        resp = client.put(f"/api/accounts/{user.account_id}", headers=headers, json={})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "ADMIN_REQUIRED"

    def test_non_admin_members_endpoint_403(self, client, member):
        user, headers = member
        url = f"/api/accounts/{user.account_id}/members"
        assert _code(client.get(url, headers=headers)) == "ADMIN_REQUIRED"
        assert _code(client.post(url, headers=headers, json={})) == "ADMIN_REQUIRED"

    def test_must_change_password_blocks_admin_api(self, client, db):
        user = ensure_test_user(db, username="pwd-pending", password="pwd-pending-1",
                                role="admin")
        database.set_maintenance_mode(True)
        try:
            user.must_change_password = True
            db.commit()
        finally:
            database.set_maintenance_mode(False)
        token = issue_test_token(db, user)
        resp = client.get("/api/auth/users",
                          headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 403, resp.text
        assert _code(resp) == "PASSWORD_CHANGE_REQUIRED"

    def test_disabled_guard_does_not_block(self, monkeypatch):
        monkeypatch.delenv("AUTH_GUARD_ENABLED", raising=False)
        with IsolatedTestClient(app, token_provider=False) as raw:
            raw.headers.update({"X-Operator": "user"})
            account_id = raw.get("/api/accounts").json()[0]["id"]
            resp = raw.get("/api/products", headers={"X-Account-ID": str(account_id)})
        assert resp.status_code == 200, resp.text
