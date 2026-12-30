"""测试登录身份：为进程内 HTTP 测试签发真实令牌。

不绕过认证，也不调用 /api/auth/login —— 登录限流是进程内 20 次/5 分钟，
测试按类反复登录会互相打成 429。这里直接写 users / user_tokens，令牌生成与
有效期复用 routers.auth 的实现，避免夹具与认证实现漂移。

约定：
- 只有当前库已有账本时才创建测试账号；空库引导类用例不会被注入用户；
- HTTP 客户端只自动补 Authorization，不补 X-Account-ID，缺账本头的既有断言
  仍按原语义暴露。
"""
import hashlib
from datetime import datetime

import database
import models
from services.passwords import generate_salt, hash_password

TEST_ADMIN_USERNAME = "test-admin"
TEST_ADMIN_PASSWORD = "test-admin-pass-1"
# AI 通道的服务账号：登录后 operator 记录为 'ai'，与前端用户区分（X-Operator: ai）
TEST_AI_USERNAME = "ai"
TEST_AI_PASSWORD = "test-ai-pass-1"

# (engine id, user id) -> (raw token, sha256(token))；库被重建后令牌行消失，自动重签
_TOKEN_CACHE = {}


def ensure_test_user(db=None, account_id=None, username=TEST_ADMIN_USERNAME,
                     password=TEST_ADMIN_PASSWORD, role="admin"):
    """确保当前测试库有可登录账号；库里没有账本时返回 None。"""
    own = db is None
    if own:
        db = database.SessionLocal()
    try:
        account = None
        if account_id is not None:
            account = db.query(models.Account).filter(models.Account.id == account_id).first()
        if account is None:
            account = db.query(models.Account).order_by(models.Account.id).first()
        if account is None:
            return None
        user = db.query(models.User).filter(models.User.username == username).first()
        if user is None:
            salt = generate_salt()
            user = models.User(
                username=username,
                password_hash=hash_password(password, salt),
                password_salt=salt,
                account_id=account.id,
                role=role,
                is_active=True,
                failed_login_count=0,
                must_change_password=False,
            )
            db.add(user)
            _commit(db)
            db.refresh(user)
        # 每个测试账号同样要有一条成员行；B2 之后非管理员靠它判断账本可见性。
        # AI 服务账号按 4A 口径授予全部现有账本，其余账号只授予自己与当前账本。
        if username == TEST_AI_USERNAME:
            account_ids = [row[0] for row in db.query(models.Account.id).all()]
        else:
            account_ids = {user.account_id, account.id}
        for target_id in account_ids:
            _ensure_membership(db, user, target_id)
        return user
    finally:
        if own:
            db.close()


# 保留旧名字，避免已有调用点改名
def ensure_test_admin(db=None, account_id=None, username=TEST_ADMIN_USERNAME,
                      password=TEST_ADMIN_PASSWORD, role="admin"):
    return ensure_test_user(db, account_id=account_id, username=username,
                            password=password, role=role)


def issue_test_token(db, user):
    """给用户写一条真实 UserToken 并返回 access token 原文。"""
    from instance_identity import get_restore_epoch
    from ledger_identity import new_ledger_uid
    from routers.auth import ACCESS_TOKEN_TTL, REFRESH_TOKEN_TTL, _make_token_pair

    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = datetime.now()
    db.add(models.UserToken(
        user_id=user.id,
        session_uid=new_ledger_uid(),
        restore_epoch=get_restore_epoch(),
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    ))
    _commit(db)
    return access_raw


def test_auth_headers(account_id=None, db=None, session_factory=None,
                      username=TEST_ADMIN_USERNAME):
    """返回 {"Authorization": ...}；当前库没有账本时返回空字典。"""
    own = db is None
    if own:
        db = session_factory() if session_factory is not None else database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.username == username).first()
        if user is None:
            role = "user" if username == TEST_AI_USERNAME else "admin"
            password = TEST_AI_PASSWORD if username == TEST_AI_USERNAME else TEST_ADMIN_PASSWORD
            user = ensure_test_user(db, account_id=account_id, username=username,
                                    password=password, role=role)
        if user is None:
            return {}
        key = (id(db.get_bind()), user.id)
        cached = _TOKEN_CACHE.get(key)
        if cached is not None:
            alive = db.query(models.UserToken.id).filter(
                models.UserToken.access_token_hash == cached[1],
                models.UserToken.access_expires_at > datetime.now(),
            ).first()
            if alive is not None:
                return {"Authorization": f"Bearer {cached[0]}"}
        token = issue_test_token(db, user)
        _TOKEN_CACHE[key] = (token, hashlib.sha256(token.encode()).hexdigest())
        return {"Authorization": f"Bearer {token}"}
    finally:
        if own:
            db.close()


def _commit(db):
    """测试库可能挂着写权限守卫；夹具代写只在提交这一小段放开。"""
    database.set_maintenance_mode(True)
    try:
        db.commit()
    finally:
        database.set_maintenance_mode(False)


def _ensure_membership(db, user, account_id):
    exists = db.query(models.UserAccount.id).filter(
        models.UserAccount.user_id == user.id,
        models.UserAccount.account_id == account_id,
    ).first()
    if exists is None:
        db.add(models.UserAccount(user_id=user.id, account_id=account_id,
                                  granted_by="system:test-fixture"))
        _commit(db)


def login_test_mcp_host(client, instance_id: str) -> dict:
    """仅独占合成测试进程，通过真实HTTP登录给同一MCP宿主提供实际凭据。"""
    import os
    from workspace import get_test_run_id

    if not get_test_run_id():
        raise RuntimeError("仅隔离测试工作区可签入合成MCP宿主")
    response = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME,
        "password": TEST_ADMIN_PASSWORD}, headers={"X-Instance-ID": instance_id, "X-Operator": "user"})
    if response.status_code != 200:
        raise AssertionError(f"隔离MCP宿主登录失败（HTTP {response.status_code}）")
    access = response.json()["access_token"]
    os.environ["INVENTORY_MCP_ACCESS_TOKEN"] = access
    return {"Authorization": "Bearer " + access}
