"""#300 权限初步迭代：管理员建号 + role 字段打底

bigboss 拍板（2026-11-07）：
- 仅管理员建号，不开放公开注册页
- 新用户挂默认账本（与建号管理员同一 account_id），本期不做数据隔离
- users.role 打底：存量用户一律 admin（LEGACY_BACKFILL 显式登记，不按列类型猜）

本期只有「建号 / 用户列表」两个接口挂权限判断，其余接口不动；
修改密码链路（已存在）在建号后顺手回归。
"""
import hashlib
import uuid

import pytest
from sqlalchemy import inspect as sa_inspect, text

import database
import models
from migrations.auto_migrate import LEGACY_BACKFILL, run as auto_migrate_run


def _pbkdf2(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()


def _make_user(db, username, password, role, account_id=1):
    salt = uuid.uuid4().hex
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


@pytest.fixture
def admin_user(db):
    return _make_user(db, f"admin-300-{uuid.uuid4().hex[:8]}", "admin-pass-123", "admin")


@pytest.fixture
def user_headers(client, db, admin_user):
    """role='user' 的普通用户（由管理员建号产生后直接用同形状数据模拟）"""
    plain = _make_user(db, f"member-300-{uuid.uuid4().hex[:8]}", "member-pass-123", "user")
    resp = client.post("/api/auth/login", json={
        "username": plain.username, "password": "member-pass-123",
    })
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def admin_headers(client, admin_user):
    resp = client.post("/api/auth/login", json={
        "username": admin_user.username, "password": "admin-pass-123",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "admin", "登录响应必须带角色，前端菜单显隐靠它"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


class TestCreateUserByAdmin:
    """POST /api/auth/users：仅管理员可建号，新号挂同一账本。"""

    def test_admin_creates_user(self, client, admin_headers, admin_user, db):
        resp = client.post("/api/auth/users", headers=admin_headers, json={
            "username": "newcomer-300", "password": "fresh-pass-123",
        })

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["username"] == "newcomer-300"
        assert body["role"] == "user"
        # 建号不是登录：不发生令牌
        assert "access_token" not in body
        assert "refresh_token" not in body

        row = db.query(models.User).filter(models.User.username == "newcomer-300").one()
        assert row.role == "user"
        assert row.account_id == admin_user.account_id, "新号必须挂建号管理员的账本"
        assert row.password_salt is not None, "新号必须是 PBKDF2 口令"
        assert row.is_active is True

    def test_created_user_can_login_and_change_own_password(self, client, admin_headers):
        created = client.post("/api/auth/users", headers=admin_headers, json={
            "username": "selfcare-300", "password": "first-pass-123",
        })
        assert created.status_code == 200, created.text

        login = client.post("/api/auth/login", json={
            "username": "selfcare-300", "password": "first-pass-123",
        })
        assert login.status_code == 200, login.text
        assert login.json()["role"] == "user", "建出的号登录后角色必须是 user"
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        changed = client.post("/api/auth/change-password", headers=headers, json={
            "old_password": "first-pass-123", "new_password": "second-pass-456",
        })
        assert changed.status_code == 200, changed.text

        old_relogin = client.post("/api/auth/login", json={
            "username": "selfcare-300", "password": "first-pass-123",
        })
        assert old_relogin.status_code == 401, "改密后旧口令必须失效"
        new_relogin = client.post("/api/auth/login", json={
            "username": "selfcare-300", "password": "second-pass-456",
        })
        assert new_relogin.status_code == 200, new_relogin.text

    def test_duplicate_username_rejected(self, client, admin_headers, admin_user):
        resp = client.post("/api/auth/users", headers=admin_headers, json={
            "username": admin_user.username, "password": "whatever-123",
        })

        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "AUTH_USERNAME_TAKEN"
        assert error["action"] == "user_input"

    def test_short_password_rejected(self, client, admin_headers):
        resp = client.post("/api/auth/users", headers=admin_headers, json={
            "username": "weak-300", "password": "abc12",
        })
        assert resp.status_code == 422, resp.text

    def test_non_admin_forbidden(self, client, user_headers):
        resp = client.post("/api/auth/users", headers=user_headers, json={
            "username": "sneaky-300", "password": "whatever-123",
        })

        assert resp.status_code == 403, resp.text
        error = resp.json()["error"]
        assert error["code"] == "AUTH_USER_MANAGE_FORBIDDEN"
        assert error["action"] == "contact_admin"

    def test_unauthenticated_rejected(self, client):
        resp = client.post("/api/auth/users", json={
            "username": "anon-300", "password": "whatever-123",
        })
        assert resp.status_code == 401, resp.text


class TestListUsers:
    """GET /api/auth/users：仅管理员可看用户列表。"""

    def test_admin_lists_users_with_role(self, client, admin_headers, db):
        _make_user(db, f"viewer-300-{uuid.uuid4().hex[:8]}", "viewer-pass-123", "user")

        resp = client.get("/api/auth/users", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        users = resp.json()["users"]
        assert isinstance(users, list) and len(users) >= 2
        names = {u["username"] for u in users}
        roles = {u["role"] for u in users}
        assert "admin" in roles and "user" in roles
        assert all({"username", "role", "is_active", "created_at"} <= set(u) for u in users)

    def test_non_admin_forbidden(self, client, user_headers):
        resp = client.get("/api/auth/users", headers=user_headers)
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "AUTH_USER_MANAGE_FORBIDDEN"


class TestMeReturnsRole:
    """/api/auth/me 带 role，前端菜单显隐依据。"""

    def test_admin_me_role(self, client, admin_headers):
        resp = client.get("/api/auth/me", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["role"] == "admin"

    def test_user_me_role(self, client, user_headers):
        resp = client.get("/api/auth/me", headers=user_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["role"] == "user"


class TestRoleBackfill:
    """旧库升级：存量用户一律 admin，由 LEGACY_BACKFILL 显式登记，不按列类型猜。"""

    def test_backfill_registered(self):
        assert LEGACY_BACKFILL.get(("users", "role")) == "'admin'"

    def test_auto_migrate_backfills_existing_users_as_admin(self, tmp_path):
        """老形状 users 表（无 role 列）升级后：列补上，存量行读到 'admin'。"""
        from sqlalchemy import create_engine
        from database import Base

        engine = create_engine(f"sqlite:///{tmp_path}/legacy.db")
        with engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    username VARCHAR(50) NOT NULL UNIQUE,
                    password_hash VARCHAR(128) NOT NULL,
                    password_salt VARCHAR(32),
                    account_id INTEGER NOT NULL,
                    is_active BOOLEAN,
                    created_at DATETIME
                )
            """))
            conn.execute(text(
                "INSERT INTO users (username, password_hash, password_salt, account_id, is_active) "
                "VALUES ('bigboss', 'x', 'y', 1, 1)"
            ))

        auto_migrate_run(engine, Base)

        cols = {c["name"]: c for c in sa_inspect(engine).get_columns("users")}
        assert "role" in cols, "users.role 列必须被自动迁移补上"
        with engine.connect() as conn:
            role = conn.execute(text("SELECT role FROM users WHERE username='bigboss'")).scalar()
        assert role == "admin", "存量用户必须读为 admin，不是 user"
        engine.dispose()
