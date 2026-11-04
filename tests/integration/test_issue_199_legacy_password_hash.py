"""#199 旧口令密钥不得留在源码里

旧格式 = 单轮 SHA256(口令:固定密钥)，密钥一旦进源码，拿到 password_hash 就能离线重算。
现在密钥只从 LEGACY_PASSWORD_SECRET 环境变量取；缺配置时兼容校验直接报错，
绝不回退任何内置值——等价于旧格式用户在配置好之前登不进来，这是有意的。
兼容分支本身留给扫描结果再决定删不删。
"""
import hashlib
import uuid

import pytest
from models import User
from routers.auth import LEGACY_PASSWORD_SECRET_ENV, _hash_password, _old_hash

TEST_SECRET = "injected-test-secret-for-199"


def _legacy_username(tag):
    return f"legacy-199-{tag}"


@pytest.fixture
def legacy_user(db, monkeypatch):
    """建一个旧格式用户并把测试密钥注入环境。"""
    monkeypatch.setenv(LEGACY_PASSWORD_SECRET_ENV, TEST_SECRET)
    user = User(
        username=_legacy_username(uuid.uuid4().hex[:8]),
        password_hash=_old_hash("legacy-pass-9", TEST_SECRET),
        password_salt=None,
        account_id=1,
        is_active=True,
    )
    db.add(user)
    db.commit()
    return user


class TestSecretNotInSource:
    """AC：源码与仓库内不再出现旧密钥字面量。"""

    def test_literal_absent_from_backend_sources(self):
        from pathlib import Path

        backend = Path(__file__).resolve().parents[2] / "backend"
        offenders = [
            str(p.relative_to(backend.parent))
            for p in backend.rglob("*.py")
            if "ARCHIVE" not in str(p) and "inventory-system-2024" in p.read_text(encoding="utf-8")
        ]
        assert offenders == []

    def test_auth_reads_secret_from_env(self):
        import inspect

        from routers import auth

        source = inspect.getsource(auth)
        assert "os.environ" in source and LEGACY_PASSWORD_SECRET_ENV in source
        assert not hasattr(auth, "_OLD_SECRET")


class TestLegacyLoginWithConfiguredSecret:

    def test_configured_secret_allows_login_and_upgrades_hash(self, client, db, legacy_user):
        resp = client.post("/api/auth/login", json={
            "username": legacy_user.username, "password": "legacy-pass-9",
        })
        assert resp.status_code == 200, resp.text

        db.refresh(legacy_user)
        assert legacy_user.password_salt is not None, "登录成功后必须升级成新哈希"
        assert legacy_user.password_hash == _hash_password(
            "legacy-pass-9", legacy_user.password_salt)
        assert hashlib.sha256(
            f"legacy-pass-9:{TEST_SECRET}".encode()).hexdigest() != legacy_user.password_hash

    def test_wrong_password_still_401(self, client, db, legacy_user):
        resp = client.post("/api/auth/login", json={
            "username": legacy_user.username, "password": "guess-me",
        })
        assert resp.status_code == 401, resp.text
        db.refresh(legacy_user)
        assert legacy_user.password_salt is None, "校验失败不得升级哈希"


class TestLegacyLoginWithoutSecret:
    """缺配置必须报错，不能静默放行也不能静默拒绝成"密码错误"。"""

    def test_missing_secret_refuses_explicitly(self, client, db, legacy_user, monkeypatch):
        monkeypatch.delenv(LEGACY_PASSWORD_SECRET_ENV, raising=False)

        resp = client.post("/api/auth/login", json={
            "username": legacy_user.username, "password": "legacy-pass-9",
        })

        assert resp.status_code == 503, resp.text
        assert LEGACY_PASSWORD_SECRET_ENV in resp.text
        db.refresh(legacy_user)
        assert legacy_user.password_salt is None

    def test_modern_user_unaffected_by_missing_secret(self, client, db, monkeypatch):
        """pbkdf2 用户不碰兼容分支，缺密钥不该影响他们。"""
        monkeypatch.delenv(LEGACY_PASSWORD_SECRET_ENV, raising=False)
        salt = "0123456789abcdef0123456789abcdef"
        username = f"modern-199-{uuid.uuid4().hex[:8]}"
        user = User(
            username=username,
            password_hash=_hash_password("fresh-pass", salt),
            password_salt=salt,
            account_id=1,
            is_active=True,
        )
        db.add(user)
        db.commit()

        resp = client.post("/api/auth/login", json={
            "username": username, "password": "fresh-pass",
        })
        assert resp.status_code == 200, resp.text
