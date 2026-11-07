import hashlib
import logging
import secrets
import time
import os
from collections import defaultdict
from datetime import datetime, timedelta
from fastapi import APIRouter, HTTPException, Depends, Header
from sqlalchemy.orm import Session
from sqlalchemy import or_
from database import get_db
from dependencies import get_user_from_token
from enums import UserRole
from errors import BusinessError, ErrorCode
import models
from models import Account
from schemas.user import (
    LoginRequest, LoginResponse,
    InitialSetupRequest, AutoLoginSetupRequest,
    RefreshRequest, RefreshResponse,
    ChangePasswordRequest, UserInfoResponse, LogoutResponse,
    CreateUserRequest, UserCreatedResponse, UserListResponse, UserListItem,
)
from services.taxpayer_history import record_initial_history, validate_initial_tax_fields

router = APIRouter(tags=["认证"])

ACCESS_TOKEN_TTL = timedelta(hours=2)
REFRESH_TOKEN_TTL = timedelta(days=7)

# 登录频率限制（进程内，重启清零）
_login_attempts: dict[str, list[float]] = defaultdict(list)
_MAX_LOGIN_ATTEMPTS = 100
_LOGIN_WINDOW = 300  # 5 分钟


def _check_login_rate_limit(username: str):
    now = time.time()
    attempts = _login_attempts[username]
    _login_attempts[username] = [t for t in attempts if now - t < _LOGIN_WINDOW]
    if len(_login_attempts[username]) >= _MAX_LOGIN_ATTEMPTS:
        raise HTTPException(status_code=429, detail="登录尝试次数过多，请5分钟后再试")
    _login_attempts[username].append(now)


@router.get("/api/auth/has-users")
def has_users(db: Session = Depends(get_db)):
    count = db.query(models.User).count()
    return {"hasUsers": count > 0}


@router.post("/api/auth/register", response_model=LoginResponse)
def register(body: InitialSetupRequest, db: Session = Depends(get_db)):
    if db.query(models.User).count() > 0:
        raise HTTPException(status_code=403, detail="系统已初始化，无法重复注册")

    validate_initial_tax_fields(body.taxpayer_type, body.urban_tax_rate_tier)
    account = db.query(models.Account).first()
    if account is None:
        account = Account(name="默认账本", type="company", code="default",
                          taxpayer_type_l3=body.taxpayer_type,
                          urban_tax_rate_tier_l3=body.urban_tax_rate_tier)
        db.add(account)
        db.flush()
    record_initial_history(db, account, account.taxpayer_type_l3)

    salt = _generate_salt()
    user = models.User(
        username=body.username,
        password_hash=_hash_password(body.password, salt),
        password_salt=salt,
        account_id=account.id,
        role=UserRole.ADMIN,
        is_active=True,
    )
    db.add(user)
    db.flush()

    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = datetime.now()
    token = models.UserToken(
        user_id=user.id,
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    )
    db.add(token)
    db.commit()

    return LoginResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        username=user.username,
        account_id=user.account_id,
        role=user.role,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
    )

logger = logging.getLogger("inventory")


def _generate_salt() -> str:
    return secrets.token_hex(16)


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000).hex()


def _reject_legacy_format(user) -> None:
    """password_salt 为 NULL = 旧格式（单轮 SHA256 + 固定密钥），不再校验。

    从旧备份恢复账本可能带回这种行，处置是为其重置成 PBKDF2 口令，
    不是把旧算法与密钥请回源码。
    """
    logger.warning("账号 %s(id=%s) 口令仍是旧格式，已拒绝校验", user.username, user.id)
    raise BusinessError(
        code=ErrorCode.LEGACY_PASSWORD_FORMAT_UNSUPPORTED,
        data={"user_id": user.id},
    )


def _make_token_pair() -> tuple[str, str, str, str]:
    access_raw = secrets.token_urlsafe(32)
    refresh_raw = secrets.token_urlsafe(32)
    return (
        access_raw,
        hashlib.sha256(access_raw.encode()).hexdigest(),
        refresh_raw,
        hashlib.sha256(refresh_raw.encode()).hexdigest(),
    )


@router.post("/api/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, db: Session = Depends(get_db)):
    _check_login_rate_limit(body.username)
    user = db.query(models.User).filter(
        models.User.username == body.username,
        models.User.is_active == True,
    ).first()
    if user is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    # 旧格式（password_salt 为 NULL）不再校验，直接拒；只有 PBKDF2 口令可登录
    if user.password_salt is None:
        _reject_legacy_format(user)

    if not secrets.compare_digest(user.password_hash, _hash_password(body.password, user.password_salt)):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = datetime.now()
    token = models.UserToken(
        user_id=user.id,
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    )
    db.add(token)
    db.commit()

    return LoginResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        username=user.username,
        account_id=user.account_id,
        role=user.role,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
    )


@router.post("/api/auth/auto-login", response_model=LoginResponse)
def auto_login(body: AutoLoginSetupRequest, db: Session = Depends(get_db)):
    """首次初始化：仅当数据库无用户时可用。
    自动创建默认账本 + admin 账号，口令取 AUTO_LOGIN_PASSWORD 环境变量；
    没配该变量即拒绝建号——猜一个口令写进哈希，等于给任何知道这条路径的人留门。
    纳税人类型与城建税档次由请求显式携带，不落默认值。"""
    if db.query(models.User).count() > 0:
        raise HTTPException(status_code=403, detail="auto-login 仅限首次初始化使用，请通过正常登录")

    pwd = os.environ.get("AUTO_LOGIN_PASSWORD")
    if not pwd:
        raise BusinessError(code=ErrorCode.AUTO_LOGIN_PASSWORD_NOT_CONFIGURED)

    validate_initial_tax_fields(body.taxpayer_type, body.urban_tax_rate_tier)
    from models import Account
    acct = db.query(Account).first()
    if acct is None:
        acct = Account(name="默认账本", type="company", code="default",
                       taxpayer_type_l3=body.taxpayer_type,
                       urban_tax_rate_tier_l3=body.urban_tax_rate_tier)
        db.add(acct)
        db.flush()
    record_initial_history(db, acct, acct.taxpayer_type_l3)
    salt = _generate_salt()
    user = models.User(
        username="admin",
        password_hash=_hash_password(pwd, salt),
        password_salt=salt,
        account_id=acct.id,
        role=UserRole.ADMIN,
        is_active=True,
    )
    db.add(user)
    db.flush()

    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = datetime.now()
    token = models.UserToken(
        user_id=user.id,
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    )
    db.add(token)
    db.commit()

    return LoginResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        username=user.username,
        account_id=user.account_id,
        role=user.role,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
    )


@router.post("/api/auth/refresh", response_model=RefreshResponse)
def refresh_token(body: RefreshRequest, db: Session = Depends(get_db)):
    refresh_hash = hashlib.sha256(body.refresh_token.encode()).hexdigest()
    now = datetime.now()
    row = db.query(models.UserToken).filter(
        models.UserToken.refresh_token_hash == refresh_hash,
        models.UserToken.refresh_expires_at > now,
    ).first()
    if row is None:
        raise HTTPException(status_code=401, detail="刷新令牌无效或已过期")

    user = db.query(models.User).filter(models.User.id == row.user_id, models.User.is_active == True).first()
    if user is None:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用")

    # 生成新 access token，复用同一 refresh token
    access_raw = secrets.token_urlsafe(32)
    access_hash = hashlib.sha256(access_raw.encode()).hexdigest()
    row.access_token_hash = access_hash
    row.access_expires_at = now + ACCESS_TOKEN_TTL
    db.commit()

    return RefreshResponse(
        access_token=access_raw,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
    )


@router.post("/api/auth/change-password")
def change_password(body: ChangePasswordRequest, db: Session = Depends(get_db),
                    authorization: str = Header("", alias="Authorization")):
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")

    # 验证旧密码：只支持 PBKDF2 格式，旧格式一律拒
    if user.password_salt is None:
        _reject_legacy_format(user)

    if not secrets.compare_digest(user.password_hash, _hash_password(body.old_password, user.password_salt)):
        raise HTTPException(status_code=422, detail="旧密码错误")

    # 换新盐 + 新哈希
    user.password_salt = _generate_salt()
    user.password_hash = _hash_password(body.new_password, user.password_salt)
    # 使该用户所有 token 失效
    db.query(models.UserToken).filter(models.UserToken.user_id == user.id).delete()
    db.commit()

    return {"message": "密码修改成功，请重新登录"}


@router.get("/api/auth/me", response_model=UserInfoResponse)
def get_me(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")
    return UserInfoResponse(username=user.username, account_id=user.account_id,
                            is_active=user.is_active, role=user.role)


def _require_admin(authorization: str, db: Session) -> models.User:
    """建号/用户管理本期唯二的权限关口；其余接口不做角色区分（下期权限迭代再收）。"""
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")
    if user.role != UserRole.ADMIN:
        raise BusinessError(code=ErrorCode.AUTH_USER_MANAGE_FORBIDDEN)
    return user


@router.post("/api/auth/users", response_model=UserCreatedResponse)
def create_user(body: CreateUserRequest, db: Session = Depends(get_db),
                authorization: str = Header("", alias="Authorization")):
    """管理员建号：新号挂建号管理员的账本、角色固定 'user'；建号不是登录，不发生令牌。"""
    admin = _require_admin(authorization, db)
    exists = db.query(models.User).filter(models.User.username == body.username).first()
    if exists is not None:
        raise BusinessError(
            code=ErrorCode.AUTH_USERNAME_TAKEN,
            data={"username": body.username},
        )

    salt = _generate_salt()
    user = models.User(
        username=body.username,
        password_hash=_hash_password(body.password, salt),
        password_salt=salt,
        account_id=admin.account_id,
        role=UserRole.USER,
        is_active=True,
    )
    db.add(user)
    db.commit()

    return UserCreatedResponse(id=user.id, username=user.username,
                               role=user.role, account_id=user.account_id)


@router.get("/api/auth/users", response_model=UserListResponse)
def list_users(db: Session = Depends(get_db),
               authorization: str = Header("", alias="Authorization")):
    _require_admin(authorization, db)
    rows = db.query(models.User).order_by(models.User.id).all()
    return UserListResponse(users=[
        UserListItem(
            id=u.id,
            username=u.username,
            role=u.role,
            is_active=u.is_active,
            created_at=u.created_at.strftime("%Y-%m-%d %H:%M") if u.created_at else "",
        )
        for u in rows
    ])


@router.post("/api/auth/logout", response_model=LogoutResponse)
def logout(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")
    # 仅清除当前会话 token，不影响其他设备
    token = authorization[7:]
    current_hash = hashlib.sha256(token.encode()).hexdigest()
    db.query(models.UserToken).filter(models.UserToken.access_token_hash == current_hash).delete()
    db.commit()
    return LogoutResponse(message="已退出登录")


def _resolve_user(authorization: str, db: Session) -> models.User | None:
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:]
    return get_user_from_token(token, db)
