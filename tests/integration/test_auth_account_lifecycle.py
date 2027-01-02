"""账号体系完整链路：空库初始化、锁定、令牌轮换、管理员重置/启停。

覆盖本次改动的外部契约；不依赖邮件或网络。
"""
import uuid

import pytest

import models
from services.passwords import generate_salt, hash_password


def _pbkdf2(password: str, salt: str) -> str:
    return hash_password(password, salt)


def _make_user(db, username, password, role, account_id=1):
    salt = generate_salt()
    user = models.User(
        username=username,
        password_hash=_pbkdf2(password, salt),
        password_salt=salt,
        account_id=account_id,
        is_active=True,
        role=role,
        failed_login_count=0,
        must_change_password=False,
    )
    db.add(user)
    db.commit()
    return user


def _login(client, username, password):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _headers(resp):
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


class TestBootstrap:
    """空库第一次启动：网页可创建首个管理员；建完后入口关闭。"""

    def test_bootstrap_status_and_first_admin(self, client, db, empty_workspace):
        status = client.get("/api/auth/bootstrap-status")
        assert status.status_code == 200
        assert status.json() == {
            "has_users": False, "has_active_admin": False, "can_bootstrap": True,
        }

        created = client.post("/api/auth/register", json={
            "username": "first-admin",
            "password": "first-admin-pass-1",
            "taxpayer_type": "small_scale",
            "urban_tax_rate_tier": "city",
        })
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["role"] == "admin"
        assert body["must_change_password"] is False
        assert body["access_token"]

        after = client.get("/api/auth/bootstrap-status").json()
        assert after == {
            "has_users": True, "has_active_admin": True, "can_bootstrap": False,
        }

        second = client.post("/api/auth/register", json={
            "username": "second-admin",
            "password": "second-admin-pass-1",
            "taxpayer_type": "small_scale",
            "urban_tax_rate_tier": "city",
        })
        assert second.status_code == 403, second.text


class TestPasswordPolicy:
    """空库建首个管理员时，弱口令必须被挡在 422。"""

    def test_weak_password_rejected(self, client):
        resp = client.post("/api/auth/register", json={
            "username": "weak-admin",
            "password": "abcdefgh",
            "taxpayer_type": "small_scale",
            "urban_tax_rate_tier": "city",
        })
        assert resp.status_code == 422, resp.text
        assert "数字" in resp.json()["error"]["message"]


class TestLoginLockout:
    def test_lockout_and_admin_unlock(self, client, db):
        admin = _make_user(db, f"lock-admin-{uuid.uuid4().hex[:6]}", "lock-admin-pass-1", "admin")
        target = _make_user(db, f"lock-user-{uuid.uuid4().hex[:6]}", "lock-user-pass-1", "user")

        for _ in range(5):
            resp = _login(client, target.username, "wrong-pass-1")
        assert resp.status_code == 429, resp.text
        assert resp.json()["error"]["code"] == "AUTH_ACCOUNT_LOCKED"
        assert resp.headers.get("Retry-After")

        # 停用账号 + 错误口令仍是 401，不能靠 403 枚举用户名
        disabled = _make_user(db, f"disabled-{uuid.uuid4().hex[:6]}", "disabled-pass-1", "user")
        import database
        database.set_maintenance_mode(True)
        try:
            disabled.is_active = False
            db.commit()
        finally:
            database.set_maintenance_mode(False)
        wrong = _login(client, disabled.username, "wrong-pass-1")
        assert wrong.status_code == 401, wrong.text
        right = _login(client, disabled.username, "disabled-pass-1")
        assert right.status_code == 403, right.text

        # 锁定期间即使口令正确也进不来
        still_locked = _login(client, target.username, "lock-user-pass-1")
        assert still_locked.status_code == 429, still_locked.text

        admin_login = _login(client, admin.username, "lock-admin-pass-1")
        assert admin_login.status_code == 200, admin_login.text
        headers = _headers(admin_login)

        unlock = client.post(f"/api/auth/users/{target.id}/unlock", headers=headers)
        assert unlock.status_code == 200, unlock.text
        assert unlock.json()["locked_until"] is None
        assert unlock.json()["failed_login_count"] == 0

        assert _login(client, target.username, "lock-user-pass-1").status_code == 200


class TestRefreshRotation:
    def test_refresh_token_rotates_and_old_value_dies(self, client, db):
        user = _make_user(db, f"refresh-{uuid.uuid4().hex[:6]}", "refresh-pass-1", "user")
        login = _login(client, user.username, "refresh-pass-1")
        assert login.status_code == 200
        first_refresh = login.json()["refresh_token"]

        rotated = client.post("/api/auth/refresh", json={"refresh_token": first_refresh})
        assert rotated.status_code == 200, rotated.text
        new_refresh = rotated.json()["refresh_token"]
        assert new_refresh and new_refresh != first_refresh

        reuse = client.post("/api/auth/refresh", json={"refresh_token": first_refresh})
        assert reuse.status_code == 401, reuse.text

        me = client.get("/api/auth/me", headers={
            "Authorization": f"Bearer {rotated.json()['access_token']}"
        })
        assert me.status_code == 200, me.text

    def test_logout_is_idempotent_after_token_revoked(self, client, db):
        user = _make_user(db, f"logout-{uuid.uuid4().hex[:6]}", "logout-pass-1", "user")
        headers = _headers(_login(client, user.username, "logout-pass-1"))
        changed = client.post("/api/auth/change-password", headers=headers, json={
            "old_password": "logout-pass-1", "new_password": "logout-pass-2",
        })
        assert changed.status_code == 200, changed.text
        # 改密已吊销全部令牌；再次登出仍应成功，前端不必处理二次报错
        assert client.post("/api/auth/logout", headers=headers).status_code == 200


class TestAdminResetAndStatus:
    def test_reset_password_forces_change_and_revokes_sessions(self, client, db):
        admin = _make_user(db, f"reset-admin-{uuid.uuid4().hex[:6]}", "reset-admin-pass-1", "admin")
        user = _make_user(db, f"reset-user-{uuid.uuid4().hex[:6]}", "reset-user-pass-1", "user")
        user_headers = _headers(_login(client, user.username, "reset-user-pass-1"))

        admin_headers = _headers(_login(client, admin.username, "reset-admin-pass-1"))

        created = client.post("/api/auth/users", headers=admin_headers, json={
            "username": f"created-{uuid.uuid4().hex[:6]}",
            "password": "created-pass-1",
        })
        assert created.status_code == 200, created.text
        assert created.json()["must_change_password"] is True

        reset = client.post(f"/api/auth/users/{user.id}/reset-password",
                            headers=admin_headers, json={})
        assert reset.status_code == 200, reset.text
        temporary = reset.json()["temporary_password"]
        assert len(temporary) >= 8

        # 旧会话立即失效
        assert client.get("/api/auth/me", headers=user_headers).status_code == 401
        # 旧口令失效，临时密码可登录且要求改密
        assert _login(client, user.username, "reset-user-pass-1").status_code == 401
        relogin = _login(client, user.username, temporary)
        assert relogin.status_code == 200, relogin.text
        assert relogin.json()["must_change_password"] is True

        changed = client.post("/api/auth/change-password", headers=_headers(relogin), json={
            "old_password": temporary,
            "new_password": "brand-new-pass-2",
        })
        assert changed.status_code == 200, changed.text
        assert _login(client, user.username, "brand-new-pass-2").status_code == 200

    def test_admin_cannot_reset_own_password_here(self, client, db):
        admin = _make_user(db, f"self-admin-{uuid.uuid4().hex[:6]}", "self-admin-pass-1", "admin")
        headers = _headers(_login(client, admin.username, "self-admin-pass-1"))
        resp = client.post(f"/api/auth/users/{admin.id}/reset-password", headers=headers, json={})
        assert resp.status_code == 422, resp.text

    def test_disable_and_enable_account(self, client, db):
        admin = _make_user(db, f"toggle-admin-{uuid.uuid4().hex[:6]}", "toggle-admin-pass-1", "admin")
        user = _make_user(db, f"toggle-user-{uuid.uuid4().hex[:6]}", "toggle-user-pass-1", "user")
        headers = _headers(_login(client, admin.username, "toggle-admin-pass-1"))
        user_headers = _headers(_login(client, user.username, "toggle-user-pass-1"))

        disabled = client.post(f"/api/auth/users/{user.id}/status",
                               headers=headers, json={"is_active": False})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["is_active"] is False
        assert client.get("/api/auth/me", headers=user_headers).status_code == 401
        assert _login(client, user.username, "toggle-user-pass-1").status_code == 403

        enabled = client.post(f"/api/auth/users/{user.id}/status",
                              headers=headers, json={"is_active": True})
        assert enabled.status_code == 200, enabled.text
        assert _login(client, user.username, "toggle-user-pass-1").status_code == 200

    def test_cannot_disable_self(self, client, db):
        admin = _make_user(db, f"last-admin-{uuid.uuid4().hex[:6]}", "last-admin-pass-1", "admin")
        other_admin = _make_user(db, f"other-admin-{uuid.uuid4().hex[:6]}", "other-admin-pass-1", "admin")
        headers = _headers(_login(client, other_admin.username, "other-admin-pass-1"))

        # 自己不能停自己
        resp = client.post(f"/api/auth/users/{other_admin.id}/status",
                           headers=headers, json={"is_active": False})
        assert resp.status_code == 409, resp.text

        # 停另一个管理员可以，但最后一个管理员的兜底在 CLI helper 里单独验证
        first = client.post(f"/api/auth/users/{admin.id}/status",
                            headers=headers, json={"is_active": False})
        assert first.status_code == 200, first.text


class TestAdminCliHelpers:
    """本机恢复命令的核心动作：重置、解锁、启停（不发 HTTP）。"""

    def test_reset_password_helper(self, db):
        from scripts import auth_admin

        admin = _make_user(db, f"cli-admin-{uuid.uuid4().hex[:6]}", "cli-admin-pass-1", "admin")
        auth_admin.reset_password(db, admin.username, "cli-temp-pass-1")

        db.refresh(admin)
        assert admin.must_change_password is True
        assert admin.failed_login_count == 0
        assert admin.password_hash == _pbkdf2("cli-temp-pass-1", admin.password_salt)
        assert db.query(models.UserToken).filter(models.UserToken.user_id == admin.id).count() == 0

    def test_disable_last_admin_refused(self, db):
        from scripts import auth_admin
        from errors import BusinessError, ErrorCode, ERROR_STATUS_MAP

        admin = _make_user(db, f"cli-last-{uuid.uuid4().hex[:6]}", "cli-last-pass-1", "admin")
        # 让当前库里只剩这一个启用的管理员（同类的其它用例可能留下管理员）
        db.query(models.User).filter(models.User.id != admin.id).update({"is_active": False})
        db.commit()
        # CLI 与 HTTP 共用同一个错误码；命令行入口在 main() 里转成操作者文案。
        with pytest.raises(BusinessError) as caught:
            auth_admin.set_active(db, admin.username, False)
        assert caught.value.code == ErrorCode.AUTH_LAST_ADMIN_PROTECTED
        assert ERROR_STATUS_MAP[ErrorCode.AUTH_LAST_ADMIN_PROTECTED] == 409

    def test_generated_temporary_password_shape(self):
        from scripts import auth_admin

        first = auth_admin.generate_temporary_password()
        second = auth_admin.generate_temporary_password()
        assert first != second
        assert any(c.isalpha() for c in first) and any(c.isdigit() for c in first)
