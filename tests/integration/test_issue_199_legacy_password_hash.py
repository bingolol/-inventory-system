"""#235 旧格式口令兼容分支已删除

真实账本实测 0 个旧格式用户（scripts/scan_legacy_password_format.py 只读扫描），
所以 #199 的密钥外置换成整条分支退出：源码里不再有单轮 SHA256 校验、
不再有 LEGACY_PASSWORD_SECRET 读取。旧格式行一律 409 明确拒绝——不是 500/503，
也不是把它当"密码错误"糊过去。
"""
import hashlib
import uuid

import pytest
from models import User
from routers import auth

TEST_OLD_SECRET = "this-secret-is-no-longer-in-the-app"


def _legacy_hash(password: str) -> str:
    """测试侧自己按旧公式造一行旧格式哈希，证明应用不再提供该算法。"""
    return hashlib.sha256(f"{password}:{TEST_OLD_SECRET}".encode()).hexdigest()


def _pbkdf2_hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()


@pytest.fixture
def legacy_user(db):
    user = User(
        username=f"legacy-235-{uuid.uuid4().hex[:8]}",
        password_hash=_legacy_hash("legacy-pass-9"),
        password_salt=None,
        account_id=1,
        role="admin",
        is_active=True,
        failed_login_count=0,
        must_change_password=False,
    )
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def modern_user(db):
    salt = "0123456789abcdef0123456789abcdef"
    user = User(
        username=f"modern-235-{uuid.uuid4().hex[:8]}",
        password_hash=_pbkdf2_hash("fresh-pass", salt),
        password_salt=salt,
        account_id=1,
        role="admin",
        is_active=True,
        failed_login_count=0,
        must_change_password=False,
    )
    db.add(user)
    db.commit()
    return user


class TestLegacyBranchRemoved:
    """分支不在了：旧格式一律明确拒绝，且不落任何旧算法残留。"""

    def test_module_exposes_no_legacy_helpers(self):
        assert not hasattr(auth, "_old_hash")
        assert not hasattr(auth, "_legacy_secret")
        assert not hasattr(auth, "LEGACY_PASSWORD_SECRET_ENV")

    def test_source_has_no_legacy_algorithm_or_secret_reads(self):
        from pathlib import Path

        source = Path(auth.__file__).read_text(encoding="utf-8")

        assert "inventory-system-2024" not in source
        assert "LEGACY_PASSWORD_SECRET" not in source
        assert "sha256(f\"" not in source

    def test_correct_legacy_password_still_rejected(self, client, db, legacy_user):
        """即使口令与哈希都对得上旧公式，也必须拒——兼容分支不存在了。"""
        resp = client.post("/api/auth/login", json={
            "username": legacy_user.username, "password": "legacy-pass-9",
        })

        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "LEGACY_PASSWORD_FORMAT_UNSUPPORTED"
        assert error["action"] == "contact_admin"
        db.refresh(legacy_user)
        assert legacy_user.password_salt is None, "拒绝时不得顺手改写口令行"

    def test_change_password_rejects_legacy_row(self, client, db, modern_user):
        """已登录会话里口令行退化成旧格式时，改密同样拒而不是 500。"""
        login = client.post("/api/auth/login", json={
            "username": modern_user.username, "password": "fresh-pass",
        })
        assert login.status_code == 200, login.text
        token = login.json()["access_token"]

        modern_user.password_salt = None
        modern_user.password_hash = _legacy_hash("fresh-pass")
        db.commit()

        resp = client.post("/api/auth/change-password", json={
            "old_password": "fresh-pass", "new_password": "brand-new-pass-1",
        }, headers={"Authorization": f"Bearer {token}"})

        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "LEGACY_PASSWORD_FORMAT_UNSUPPORTED"


class TestPbkdf2PathUnchanged:
    """正例：PBKDF2 登录与改密不受影响。"""

    def test_pbkdf2_login_issues_token(self, client, modern_user):
        resp = client.post("/api/auth/login", json={
            "username": modern_user.username, "password": "fresh-pass",
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["access_token"]

    def test_pbkdf2_wrong_password_is_401(self, client, modern_user):
        resp = client.post("/api/auth/login", json={
            "username": modern_user.username, "password": "guess-me",
        })
        assert resp.status_code == 401, resp.text

    def test_pbkdf2_change_password_rotates_salt(self, client, db, modern_user):
        login = client.post("/api/auth/login", json={
            "username": modern_user.username, "password": "fresh-pass",
        })
        token = login.json()["access_token"]

        resp = client.post("/api/auth/change-password", json={
            "old_password": "fresh-pass", "new_password": "brand-new-pass-1",
        }, headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text

        db.refresh(modern_user)
        assert modern_user.password_salt != "0123456789abcdef0123456789abcdef"
        assert modern_user.password_hash == _pbkdf2_hash(
            "brand-new-pass-1", modern_user.password_salt)
