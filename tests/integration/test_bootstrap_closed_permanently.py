"""初始化入口的关闭判据：有管理员即永久关闭（#403）

两条要求：
1. 页面不给退路——首启界面只有「初始化系统」一条路，没有「已经初始化过？直接登录」这类
   把人引回登录框的链接；
2. 检测到已有管理员就不再允许初始化——register / auto-login 两个建号入口共用
   `_admin_exists` 判据，永久拒绝，不因账号停用、忘记密码或数据异常重新开放。

判据只看管理员：普通成员账号不构成「已初始化」，但只要有一个管理员，建号通道即关闭。
"""
import pytest

import models
from enums import UserRole
from errors import ErrorCode


@pytest.fixture(autouse=True)
def fresh_tables():
    """每个用例从干净库开始：本模块要精确控制「有没有管理员」。"""
    yield


def _add_user(db, username: str, role: str, *, is_active: bool = True) -> models.User:
    user = models.User(
        username=username,
        password_hash="x" * 64,
        password_salt="0" * 32,
        account_id=1,
        role=role,
        is_active=is_active,
        failed_login_count=0,
        must_change_password=False,
    )
    db.add(user)
    db.flush()
    return user


def test_无管理员时可以初始化(client):
    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is True


def test_存在管理员后初始化入口关闭(client, db):
    _add_user(db, "boss", UserRole.ADMIN)
    db.commit()

    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is False
    assert status["has_active_admin"] is True


def test_只有普通成员不算已初始化(client, db):
    """成员账号不构成「已初始化」：空库上先来一个成员，仍应允许建首个管理员。"""
    _add_user(db, "member", UserRole.USER)
    db.commit()

    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is True


def test_管理员停用后仍然关闭初始化(client, db):
    """账号停用不是重新开放建号的理由：否则任何人停用管理员就能重置系统。"""
    _add_user(db, "boss", UserRole.ADMIN, is_active=False)
    db.commit()

    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is False
    assert status["has_active_admin"] is False


def test_有管理员时register被拒(client, db):
    _add_user(db, "boss", UserRole.ADMIN)
    db.commit()

    resp = client.post("/api/auth/register", json={
        "username": "intruder", "password": "Passw0rd123",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED


def test_有管理员时auto_login也被拒(client, db, monkeypatch):
    """auto-login 是第二条建号入口，必须与 register 同判据，不能留后门。"""
    _add_user(db, "boss", UserRole.ADMIN)
    db.commit()
    monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "some-password")

    resp = client.post("/api/auth/auto-login", json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED


def test_只有成员时auto_login仍可建首个管理员(client, db, monkeypatch):
    """区分「按管理员判」与「按用户总数判」的关键用例。

    库里只有普通成员、没有管理员时，按管理员判应当放行（这才是空库语义）；
    按用户总数判会误拦。两个判据在这个场景下结论不同，本用例才真正钉住口径。
    """
    _add_user(db, "member", UserRole.USER)
    db.commit()
    monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "some-password")

    resp = client.post("/api/auth/auto-login", json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 200, (
        "只有成员不算已初始化，auto-login 应能建首个管理员；"
        f"实得 {resp.status_code} {resp.text[:200]}")
    assert resp.json()["role"] == UserRole.ADMIN


def test_只有成员时register仍可建首个管理员(client, db):
    """同上口径在 register 入口的对照用例。"""
    _add_user(db, "member", UserRole.USER)
    db.commit()

    resp = client.post("/api/auth/register", json={
        "username": "boss", "password": "Passw0rd123",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 200, (
        f"只有成员不算已初始化，实得 {resp.status_code} {resp.text[:200]}")
    assert resp.json()["role"] == UserRole.ADMIN


def test_has_users端点已下线(client):
    """has-users 是页面绕开 can_bootstrap 的备用入口，已随退路一并删除。"""
    assert client.get("/api/auth/has-users").status_code == 404
