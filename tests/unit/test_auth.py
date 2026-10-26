"""TDD: 登录认证 — 绕过 HTTP，直接测试 login 函数"""
import hashlib
import pytest
import models
from routers.auth import login, _hash_password
from schemas.user import LoginRequest


@pytest.fixture
def admin_session(db):
    """在共享内存 db 上预置 admin 用户（专用种子，不复制引擎）。"""
    db.add(models.Account(id=1, name="公司账本", type="company", code="company"))
    db.flush()
    salt = "testsalt"
    db.add(models.User(
        username="admin",
        password_hash=_hash_password("admin", salt),
        password_salt=salt,
        account_id=1, is_active=True,
    ))
    db.commit()
    return db


class TestLogin:
    def test_wrong_password_returns_401(self, admin_session):
        with pytest.raises(Exception) as exc:
            login(LoginRequest(username="admin", password="wrong"), db=admin_session)
        assert "401" in str(exc.value) or "用户名或密码错误" in str(exc.value)

    def test_correct_password_returns_token(self, admin_session):
        result = login(LoginRequest(username="admin", password="admin"), db=admin_session)
        assert result.access_token
        assert result.username == "admin"
        account = admin_session.query(models.Account).one()
        assert result.account_id == account.id
