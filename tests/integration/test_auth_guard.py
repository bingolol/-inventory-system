"""B2 全局认证边界：401/403 负向用例与账本可见性。

AUTH_GUARD_ENABLED 默认开启；关闭必须显式设 AUTH_GUARD_ENABLED=0，不靠缺省表达。
"""
import uuid

import pytest

import database
import models
from main import app
from test_support.auth import ensure_test_user, issue_test_token
from test_support.http_client import IsolatedTestClient

BOOTSTRAP_BODY = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}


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
        assert _code(resp) == "BOOTSTRAP_ALREADY_INITIALIZED"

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

    def test_temp_password_blocks_business_write_until_changed(self, client, db):
        """临时密码用户直接写业务接口被拒，改密后恢复（覆盖 106 处 get_operator）。"""
        user = ensure_test_user(db, username="temp-pwd", password="temp-pass-1",
                                role="user")
        database.set_maintenance_mode(True)
        try:
            user.must_change_password = True
            db.commit()
        finally:
            database.set_maintenance_mode(False)
        token = issue_test_token(db, user)
        headers = {"Authorization": f"Bearer {token}",
                   "X-Account-ID": str(user.account_id)}
        body = {
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"改密拦截-{uuid.uuid4().hex[:8]}",
            "sku": f"PWD-{uuid.uuid4().hex[:8]}", "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00, "category": "测试",
        }

        blocked = client.post("/api/products", json=body, headers=headers)
        assert blocked.status_code == 403, blocked.text
        assert _code(blocked) == "PASSWORD_CHANGE_REQUIRED"

        changed = client.post("/api/auth/change-password", json={
            "old_password": "temp-pass-1", "new_password": "temp-pass-2",
        }, headers={"Authorization": f"Bearer {token}"})
        assert changed.status_code == 200, changed.text

        new_token = issue_test_token(db, user)
        allowed = client.post("/api/products", json=body,
                              headers={"Authorization": f"Bearer {new_token}",
                                       "X-Account-ID": str(user.account_id)})
        assert allowed.status_code in (200, 201), allowed.text

    def test_default_guard_blocks_without_token(self, monkeypatch):
        """缺省即开启：不设置环境变量也必须拒绝无令牌请求。"""
        monkeypatch.delenv("AUTH_GUARD_ENABLED", raising=False)
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.get("/api/products")
        assert resp.status_code == 401, resp.text
        assert _code(resp) == "AUTH_REQUIRED"

    def test_explicit_disable_does_not_block(self, client, monkeypatch):
        """只有显式设成关闭值才放行；缺省不算关闭。"""
        monkeypatch.setenv("AUTH_GUARD_ENABLED", "0")
        account_id = client.get("/api/accounts").json()[0]["id"]
        with IsolatedTestClient(app, token_provider=False) as raw:
            resp = raw.get("/api/products", headers={"X-Account-ID": str(account_id)})
        assert resp.status_code == 200, resp.text
