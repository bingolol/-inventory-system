import hashlib
import logging
import secrets
import time
import os
from collections import defaultdict
from datetime import datetime, timedelta
from fastapi import APIRouter, HTTPException, Depends, Header
from sqlalchemy.orm import Session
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
    ResetPasswordRequest, ResetPasswordResponse, SetUserStatusRequest,
    BootstrapStatusResponse,
)
from services.auth_policy import LOCKOUT_MINUTES, MAX_LOGIN_FAILURES
from services.passwords import generate_salt as _generate_salt
from services.passwords import generate_temporary_password as _generate_temporary_password
from services.passwords import hash_password as _hash_password
from services.taxpayer_history import record_initial_history, validate_initial_tax_fields

router = APIRouter(tags=["认证"])

ACCESS_TOKEN_TTL = timedelta(hours=2)
REFRESH_TOKEN_TTL = timedelta(days=7)

# 登录频率限制（进程内，重启清零）：只防同一用户名被高频打爆 CPU，
# 真正的账号锁定落在 users.failed_login_count / locked_until，跨重启有效。
_login_attempts: dict[str, list[float]] = defaultdict(list)
_MAX_LOGIN_ATTEMPTS = 20
_LOGIN_WINDOW = 300  # 5 分钟

logger = logging.getLogger("inventory")

# 未知用户名也做一次同等代价的哈希，避免用响应时间枚举账号
_DUMMY_SALT = "00000000000000000000000000000000"


def _now() -> datetime:
    return datetime.now()


def _check_login_rate_limit(username: str):
    now = time.time()
    attempts = _login_attempts[username]
    _login_attempts[username] = [t for t in attempts if now - t < _LOGIN_WINDOW]
    if len(_login_attempts[username]) >= _MAX_LOGIN_ATTEMPTS:
        raise HTTPException(status_code=429, detail="登录尝试次数过多，请5分钟后再试",
                            headers={"Retry-After": str(_LOGIN_WINDOW)})
    _login_attempts[username].append(now)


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


def _purge_expired_tokens(db: Session) -> None:
    db.query(models.UserToken).filter(
        models.UserToken.refresh_expires_at <= _now()
    ).delete(synchronize_session=False)


def _issue_session(db: Session, user: models.User) -> LoginResponse:
    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = _now()
    db.add(models.UserToken(
        user_id=user.id,
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    ))
    user.last_login_at = now
    user.failed_login_count = 0
    user.locked_until = None
    db.commit()
    return LoginResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        username=user.username,
        account_id=user.account_id,
        role=user.role,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        must_change_password=bool(user.must_change_password),
    )


def _locked_seconds(user: models.User) -> int:
    if user.locked_until is None:
        return 0
    remaining = (user.locked_until - _now()).total_seconds()
    return max(0, int(remaining))


def _lockout_error(user: models.User) -> HTTPException:
    seconds = _locked_seconds(user)
    minutes = max(1, (seconds + 59) // 60)
    return HTTPException(
        status_code=429,
        detail=f"账号因连续 {MAX_LOGIN_FAILURES} 次密码错误已锁定，请 {minutes} 分钟后再试；"
               "也可由管理员在“用户管理”中解锁",
        headers={"Retry-After": str(seconds)},
    )


def _record_login_failure(db: Session, user: models.User) -> None:
    user.failed_login_count = (user.failed_login_count or 0) + 1
    if user.failed_login_count >= MAX_LOGIN_FAILURES:
        user.locked_until = _now() + timedelta(minutes=LOCKOUT_MINUTES)
    db.commit()


@router.get("/api/auth/has-users")
def has_users(db: Session = Depends(get_db)):
    count = db.query(models.User).count()
    return {"hasUsers": count > 0}


@router.get("/api/auth/bootstrap-status", response_model=BootstrapStatusResponse)
def bootstrap_status(db: Session = Depends(get_db)):
    """空库引导状态。只有完全没有任何用户时才允许网页创建首个管理员。

    库里已有用户但全部停用/忘记密码时，网页不再给出建号入口——
    那条恢复通道是本机受控命令 scripts/auth_admin.py，不与公网 UI 混用。
    """
    total = db.query(models.User).count()
    active_admins = db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
        models.User.is_active == True,
    ).count()
    return BootstrapStatusResponse(
        has_users=total > 0,
        has_active_admin=active_admins > 0,
        can_bootstrap=total == 0,
    )


@router.post("/api/auth/register", response_model=LoginResponse)
def register(body: InitialSetupRequest, db: Session = Depends(get_db)):
    """首次初始化：仅当库里没有任何用户时创建首个管理员。

    已有用户时一律拒绝；新增账号只能由管理员在“用户管理”中创建。
    """
    if db.query(models.User).count() > 0:
        raise HTTPException(status_code=403, detail="系统已初始化，请使用管理员账号登录；新账号由管理员创建")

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
        must_change_password=False,
        password_changed_at=_now(),
    )
    db.add(user)
    db.flush()
    return _issue_session(db, user)


@router.post("/api/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, db: Session = Depends(get_db)):
    _check_login_rate_limit(body.username)
    user = db.query(models.User).filter(models.User.username == body.username).first()

    # 未知用户名：仍做一次同等代价的哈希，响应与口令错误一致，不暴露账号是否存在
    if user is None:
        _hash_password(body.password, _DUMMY_SALT)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    if not user.is_active:
        raise HTTPException(status_code=403, detail="账号已停用，请联系管理员")

    if _locked_seconds(user) > 0:
        raise _lockout_error(user)

    # 旧格式（password_salt 为 NULL）不再校验，直接拒；只有 PBKDF2 口令可登录
    if user.password_salt is None:
        _reject_legacy_format(user)

    if not secrets.compare_digest(user.password_hash, _hash_password(body.password, user.password_salt)):
        _record_login_failure(db, user)
        if _locked_seconds(user) > 0:
            raise _lockout_error(user)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    _purge_expired_tokens(db)
    return _issue_session(db, user)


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
        must_change_password=False,
        password_changed_at=_now(),
    )
    db.add(user)
    db.flush()
    return _issue_session(db, user)


@router.post("/api/auth/refresh", response_model=RefreshResponse)
def refresh_token(body: RefreshRequest, db: Session = Depends(get_db)):
    """刷新令牌：每次使用都轮换，旧 refresh 立即失效。"""
    refresh_hash = hashlib.sha256(body.refresh_token.encode()).hexdigest()
    now = _now()
    row = db.query(models.UserToken).filter(
        models.UserToken.refresh_token_hash == refresh_hash,
        models.UserToken.refresh_expires_at > now,
    ).first()
    if row is None:
        raise HTTPException(status_code=401, detail="刷新令牌无效或已过期")

    user = db.query(models.User).filter(models.User.id == row.user_id, models.User.is_active == True).first()
    if user is None:
        raise HTTPException(status_code=401, detail="用户不存在或已停用")

    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    row.access_token_hash = access_hash
    row.access_expires_at = now + ACCESS_TOKEN_TTL
    row.refresh_token_hash = refresh_hash
    row.refresh_expires_at = now + REFRESH_TOKEN_TTL
    _purge_expired_tokens(db)
    db.commit()

    return RefreshResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        refresh_expires_in=int(REFRESH_TOKEN_TTL.total_seconds()),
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

    if secrets.compare_digest(_hash_password(body.new_password, user.password_salt), user.password_hash):
        raise HTTPException(status_code=422, detail="新密码不能与当前密码相同")

    # 换新盐 + 新哈希；强制改密标记清除
    user.password_salt = _generate_salt()
    user.password_hash = _hash_password(body.new_password, user.password_salt)
    user.password_changed_at = _now()
    user.must_change_password = False
    user.failed_login_count = 0
    user.locked_until = None
    # 使该用户所有 token 失效
    db.query(models.UserToken).filter(models.UserToken.user_id == user.id).delete(synchronize_session=False)
    db.commit()

    return {"message": "密码修改成功，请重新登录"}


@router.get("/api/auth/me", response_model=UserInfoResponse)
def get_me(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")
    return UserInfoResponse(
        username=user.username,
        account_id=user.account_id,
        is_active=user.is_active,
        role=user.role,
        must_change_password=bool(user.must_change_password),
    )


def _require_admin(authorization: str, db: Session) -> models.User:
    """用户管理（建号/列表/重置/启停/解锁）仅限管理员。"""
    user = _resolve_user(authorization, db)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或令牌无效")
    if user.role != UserRole.ADMIN:
        raise BusinessError(code=ErrorCode.AUTH_USER_MANAGE_FORBIDDEN)
    return user


@router.post("/api/auth/users", response_model=UserCreatedResponse)
def create_user(body: CreateUserRequest, db: Session = Depends(get_db),
                authorization: str = Header("", alias="Authorization")):
    """管理员建号：新号挂建号管理员的账本、角色固定 'user'，首次登录必须改密。"""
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
        must_change_password=True,
        password_changed_at=_now(),
    )
    db.add(user)
    db.commit()

    return UserCreatedResponse(id=user.id, username=user.username,
                               role=user.role, account_id=user.account_id,
                               must_change_password=True)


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
            must_change_password=bool(u.must_change_password),
            failed_login_count=u.failed_login_count or 0,
            locked_until=u.locked_until.strftime("%Y-%m-%d %H:%M") if u.locked_until else None,
            last_login_at=u.last_login_at.strftime("%Y-%m-%d %H:%M") if u.last_login_at else None,
        )
        for u in rows
    ])


def _get_user_or_404(db: Session, user_id: int) -> models.User:
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return user


def _revoke_user_tokens(db: Session, user_id: int) -> None:
    db.query(models.UserToken).filter(models.UserToken.user_id == user_id).delete(synchronize_session=False)


def _active_admin_count(db: Session, exclude_user_id: int | None = None) -> int:
    query = db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
        models.User.is_active == True,
    )
    if exclude_user_id is not None:
        query = query.filter(models.User.id != exclude_user_id)
    return query.count()


@router.post("/api/auth/users/{user_id}/reset-password", response_model=ResetPasswordResponse)
def admin_reset_password(user_id: int, body: ResetPasswordRequest,
                         db: Session = Depends(get_db),
                         authorization: str = Header("", alias="Authorization")):
    """管理员重置他人密码：可自带新密码，也可由服务端生成一次性临时密码。

    重置后该用户全部会话立即失效，下次登录必须先改密。
    自己的密码请走 /api/auth/change-password，避免误操作把自己锁在外面。
    """
    admin = _require_admin(authorization, db)
    target = _get_user_or_404(db, user_id)
    if target.id == admin.id:
        raise HTTPException(status_code=422, detail="重置自己的密码请使用“修改密码”，不走管理员重置")

    temporary = body.new_password or _generate_temporary_password()
    salt = _generate_salt()
    target.password_salt = salt
    target.password_hash = _hash_password(temporary, salt)
    target.password_changed_at = _now()
    target.must_change_password = True
    target.failed_login_count = 0
    target.locked_until = None
    _revoke_user_tokens(db, target.id)
    db.commit()

    return ResetPasswordResponse(username=target.username, temporary_password=temporary,
                                 must_change_password=True)


@router.post("/api/auth/users/{user_id}/status", response_model=UserListItem)
def set_user_status(user_id: int, body: SetUserStatusRequest,
                    db: Session = Depends(get_db),
                    authorization: str = Header("", alias="Authorization")):
    """启用/停用账号。停用立即吊销该用户全部会话；不能停用自己或最后一个管理员。"""
    admin = _require_admin(authorization, db)
    target = _get_user_or_404(db, user_id)
    if not body.is_active:
        if target.id == admin.id:
            raise HTTPException(status_code=409, detail="不能停用当前登录的管理员账号")
        if target.role == UserRole.ADMIN and target.is_active and _active_admin_count(db, target.id) == 0:
            raise HTTPException(status_code=409, detail="不能停用最后一个启用的管理员")
        _revoke_user_tokens(db, target.id)
    target.is_active = body.is_active
    if body.is_active:
        target.failed_login_count = 0
        target.locked_until = None
    db.commit()
    return UserListItem(
        id=target.id,
        username=target.username,
        role=target.role,
        is_active=target.is_active,
        created_at=target.created_at.strftime("%Y-%m-%d %H:%M") if target.created_at else "",
        must_change_password=bool(target.must_change_password),
        failed_login_count=target.failed_login_count or 0,
        locked_until=target.locked_until.strftime("%Y-%m-%d %H:%M") if target.locked_until else None,
        last_login_at=target.last_login_at.strftime("%Y-%m-%d %H:%M") if target.last_login_at else None,
    )


@router.post("/api/auth/users/{user_id}/unlock", response_model=UserListItem)
def unlock_user(user_id: int, db: Session = Depends(get_db),
                authorization: str = Header("", alias="Authorization")):
    """管理员解锁：清空失败计数与锁定截止时间。"""
    _require_admin(authorization, db)
    target = _get_user_or_404(db, user_id)
    target.failed_login_count = 0
    target.locked_until = None
    db.commit()
    return UserListItem(
        id=target.id,
        username=target.username,
        role=target.role,
        is_active=target.is_active,
        created_at=target.created_at.strftime("%Y-%m-%d %H:%M") if target.created_at else "",
        must_change_password=bool(target.must_change_password),
        failed_login_count=0,
        locked_until=None,
        last_login_at=target.last_login_at.strftime("%Y-%m-%d %H:%M") if target.last_login_at else None,
    )


@router.post("/api/auth/logout", response_model=LogoutResponse)
def logout(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    """退出登录：幂等。令牌已失效（如改密后已吊销）也返回成功，前端不必处理二次报错。"""
    user = _resolve_user(authorization, db)
    if user is None:
        return LogoutResponse(message="已退出登录")
    # 仅清除当前会话 token，不影响其他设备
    token = authorization[7:]
    current_hash = hashlib.sha256(token.encode()).hexdigest()
    db.query(models.UserToken).filter(models.UserToken.access_token_hash == current_hash).delete()
    _purge_expired_tokens(db)
    db.commit()
    return LogoutResponse(message="已退出登录")


def _resolve_user(authorization: str, db: Session) -> models.User | None:
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:]
    return get_user_from_token(token, db)
