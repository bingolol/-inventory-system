"""首启仅允许完全空工作区；已有账套或用户不得被匿名注册认领。"""
import pytest

import models
from enums import UserRole
from errors import ErrorCode


@pytest.fixture(autouse=True)
def fresh_tables():
    """每个用例从干净库开始：本模块要精确控制「工作区是否为空」。"""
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


def test_空工作区可以初始化(client, empty_workspace):
    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is True


def test_存在管理员后初始化入口关闭(client, db):
    _add_user(db, "boss", UserRole.ADMIN)
    db.commit()

    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is False
    assert status["has_active_admin"] is True


def test_只有普通成员也关闭匿名初始化(client, db):
    """已有成员不是空工作区，匿名入口不能重新创建管理员。"""
    _add_user(db, "member", UserRole.USER)
    db.commit()

    status = client.get("/api/auth/bootstrap-status").json()
    assert status["can_bootstrap"] is False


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


def test_只有成员时auto_login拒绝匿名建管理员(client, db, monkeypatch):
    _add_user(db, "member", UserRole.USER)
    db.commit()
    monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "some-password")

    resp = client.post("/api/auth/auto-login", json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED
    assert db.query(models.User).count() == 1


def test_只有成员时register拒绝匿名建管理员(client, db):
    _add_user(db, "member", UserRole.USER)
    db.commit()

    resp = client.post("/api/auth/register", json={
        "username": "boss", "password": "Passw0rd123",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED
    assert db.query(models.User).count() == 1


@pytest.mark.parametrize("route", ["register", "auto-login"])
def test_已有账套无管理员不得被匿名认领(client, db, monkeypatch, route):
    # 集成夹具已建立真实账套和总账，模拟缺少管理员的历史工作区。
    from models_finance import Ledger
    account_ids = tuple(row[0] for row in db.query(models.Account.id).order_by(models.Account.id))
    ledger_ids = tuple(row[0] for row in db.query(Ledger.id).order_by(Ledger.id))
    assert account_ids and ledger_ids
    assert db.query(models.User).count() == 0
    assert client.get("/api/auth/bootstrap-status").json()["can_bootstrap"] is False
    monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "some-password")
    body = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}
    if route == "register":
        body.update(username="intruder", password="Passw0rd123")
    resp = client.post(f"/api/auth/{route}", json=body)
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED
    db.expire_all()
    assert db.query(models.User).count() == 0
    assert tuple(row[0] for row in db.query(models.Account.id).order_by(models.Account.id)) == account_ids
    assert tuple(row[0] for row in db.query(Ledger.id).order_by(Ledger.id)) == ledger_ids


@pytest.mark.parametrize("route", ["register", "auto-login"])
def test_空工作区两个入口都创建完整首账(client, db, monkeypatch, empty_workspace, route):
    from account_codes import CHART_OF_ACCOUNTS
    from models_finance import Ledger, LedgerAccount
    from models import UserAccount

    monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "Passw0rd123")
    body = {"taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"}
    if route == "register":
        body.update(username="first-admin", password="Passw0rd123")
    response = client.post(f"/api/auth/{route}", json=body)
    assert response.status_code == 200, response.text
    account_id = response.json()["account_id"]
    db.expire_all()
    account = db.get(models.Account, account_id)
    ledger = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one()
    assert db.query(LedgerAccount).filter_by(ledger_id=ledger.id).count() == len(CHART_OF_ACCOUNTS)
    assert db.query(UserAccount).filter_by(account_id=account.id).count() == 1
    assert client.get("/api/auth/bootstrap-status").json()["can_bootstrap"] is False


def test_孤立总账不能由首启自动认领(client, db, empty_workspace):
    from models_finance import Ledger
    # 旧库未核实的总账允许空归属；带虚假UID的新写入会被数据库触发器拒绝。
    db.add(Ledger(code="orphan", name="历史孤立总账", type="company",
                  account_uid=None, taxpayer_type_l3="small_scale"))
    db.commit()
    assert client.get("/api/auth/bootstrap-status").json()["can_bootstrap"] is False
    response = client.post("/api/auth/register", json={
        "username": "intruder", "password": "Passw0rd123",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == ErrorCode.AUTH_REGISTRATION_CLOSED
    db.expire_all()
    assert db.query(models.Account).count() == 0
    assert db.query(models.User).count() == 0
    assert db.query(Ledger).count() == 1


def test_has_users端点已下线(client):
    """has-users 是页面绕开 can_bootstrap 的备用入口，已随退路一并删除。"""
    assert client.get("/api/auth/has-users").status_code == 404
