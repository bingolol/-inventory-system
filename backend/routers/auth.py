from __future__ import annotations

import hashlib
import logging
import secrets
import time
import os
from collections import defaultdict
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.orm import Session
from database import get_db
from dependencies import get_user_from_token
from enums import UserRole
from errors import BusinessError, ErrorCode
from services import auth_audit
import models
from models import Account, UserAccount
from schemas.user import (
    LoginRequest, LoginResponse,
    InitialSetupRequest, AutoLoginSetupRequest,
    RefreshRequest, RefreshResponse,
    ChangePasswordRequest, UserInfoResponse, LogoutResponse,
    CreateUserRequest, UserCreatedResponse, UserListResponse, UserListItem,
    ResetPasswordRequest, ResetPasswordResponse, SetUserStatusRequest,
    BootstrapStatusResponse,
)
from services.auth_policy import (
    LOCKOUT_MINUTES,
    MAX_LOGIN_FAILURES,
    disable_admin_guarded,
)
from services.passwords import generate_salt as _generate_salt
from services.passwords import generate_temporary_password as _generate_temporary_password
from services.passwords import hash_password as _hash_password
from services.taxpayer_history import record_initial_history, validate_initial_tax_fields

from instance_identity import get_restore_epoch
from ledger_identity import new_ledger_uid
from uow import begin_immediate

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
        raise BusinessError(code=ErrorCode.AUTH_LOGIN_RATE_LIMITED,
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


def _delete_token_sessions(db: Session, predicate) -> None:
    """实际注销的登录不保留私有页面提示；同一事务中先清提示再撤令牌。"""
    sessions = db.query(models.UserToken.session_uid).filter(predicate).statement
    db.query(models.UserViewContext).filter(
        models.UserViewContext.session_uid.in_(sessions)).delete(synchronize_session=False)
    db.query(models.UserToken).filter(predicate).delete(synchronize_session=False)


def _purge_expired_tokens(db: Session) -> None:
    _delete_token_sessions(db, models.UserToken.refresh_expires_at <= _now())


def _issue_session(db: Session, user: models.User, request: Request | None = None) -> LoginResponse:
    access_raw, access_hash, refresh_raw, refresh_hash = _make_token_pair()
    now = _now()
    db.add(models.UserToken(
        user_id=user.id,
        session_uid=new_ledger_uid(),
        restore_epoch=get_restore_epoch(),
        access_token_hash=access_hash,
        refresh_token_hash=refresh_hash,
        access_expires_at=now + ACCESS_TOKEN_TTL,
        refresh_expires_at=now + REFRESH_TOKEN_TTL,
    ))
    user.last_login_at = now
    user.failed_login_count = 0
    user.locked_until = None
    # 成功登录与令牌签发同事务：审计回滚则登录不成立。
    auth_audit.record(db, auth_audit.LOGIN_SUCCESS, success=True, actor=user,
                      request=request, detail={"username": user.username})
    db.commit()
    return LoginResponse(
        access_token=access_raw,
        refresh_token=refresh_raw,
        username=user.username,
        account_id=user.account_id,
        role=user.role,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        refresh_expires_in=int(REFRESH_TOKEN_TTL.total_seconds()),
        must_change_password=bool(user.must_change_password),
    )


def _locked_seconds(user: models.User) -> int:
    if user.locked_until is None:
        return 0
    remaining = (user.locked_until - _now()).total_seconds()
    return max(0, int(remaining))


def _lockout_error(user: models.User) -> BusinessError:
    seconds = _locked_seconds(user)
    minutes = max(1, (seconds + 59) // 60)
    return BusinessError(
        code=ErrorCode.AUTH_ACCOUNT_LOCKED,
        data={"retry_after_seconds": seconds, "retry_after_minutes": minutes},
        headers={"Retry-After": str(seconds)},
    )


def _record_login_failure(db: Session, user: models.User,
                          request: Request | None = None) -> bool:
    """失败计数与审计独立提交，之后调用方再抛 401/429。返回是否已触发锁定。"""
    user.failed_login_count = (user.failed_login_count or 0) + 1
    locked = user.failed_login_count >= MAX_LOGIN_FAILURES
    if locked:
        user.locked_until = _now() + timedelta(minutes=LOCKOUT_MINUTES)
    auth_audit.record(
        db, auth_audit.LOGIN_FAILURE, success=False, actor=user, request=request,
        detail={"username": user.username,
                "failed_login_count": user.failed_login_count},
    )
    if locked:
        auth_audit.record(
            db, auth_audit.LOGIN_LOCKED, success=False, actor=user, request=request,
            detail={"username": user.username,
                    "locked_until": user.locked_until.isoformat()},
        )
    db.commit()
    return locked


def _admin_exists(db: Session) -> bool:
    """初始化入口的唯一判据：库里是否已存在管理员账号。

    只看管理员而不是看用户总数：普通成员账号的存在不构成「已初始化」，
    但只要有管理员，首启建号这条通道就必须永久关闭——它是给空库用的，
    不是给「忘记密码/账号停用」用的恢复通道（恢复走本机 scripts/auth_admin.py）。
    判据只此一处，状态接口与建号接口共用，不允许两边各写一套。
    """
    return db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
    ).first() is not None


@router.get("/api/auth/bootstrap-status", response_model=BootstrapStatusResponse)
def bootstrap_status(db: Session = Depends(get_db)):
    """空库引导状态：只有库里没有任何管理员时才允许网页创建首个管理员。

    一旦存在管理员，can_bootstrap 永久为假，网页不再给出任何建号入口。
    """
    total = db.query(models.User).count()
    active_admins = db.query(models.User).filter(
        models.User.role == UserRole.ADMIN,
        models.User.is_active == True,
    ).count()
    return BootstrapStatusResponse(
        has_users=total > 0,
        has_active_admin=active_admins > 0,
        can_bootstrap=not _admin_exists(db),
    )


@router.post("/api/auth/register", response_model=LoginResponse)
def register(body: InitialSetupRequest, request: Request,
             db: Session = Depends(get_db)):
    """首次初始化：仅当库里没有任何管理员时创建首个管理员。

    一旦存在管理员就永久拒绝，不因账号停用、忘记密码或数据异常而重新开放。
    新增账号只能由管理员在「用户管理」中创建；恢复走本机 scripts/auth_admin.py。
    """
    begin_immediate(db)
    if _admin_exists(db):
        raise BusinessError(code=ErrorCode.AUTH_REGISTRATION_CLOSED)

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
        failed_login_count=0,
        must_change_password=False,
        password_changed_at=_now(),
    )
    db.add(user)
    db.flush()
    db.add(UserAccount(user_id=user.id, account_id=account.id,
                       granted_by="system:register"))
    return _issue_session(db, user, request)


@router.post("/api/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    _check_login_rate_limit(body.username)
    begin_immediate(db)
    user = db.query(models.User).filter(models.User.username == body.username).first()

    # 未知用户名：仍做一次同等代价的哈希，响应与口令错误一致，不暴露账号是否存在
    if user is None:
        _hash_password(body.password, _DUMMY_SALT)
        auth_audit.record_and_commit(
            db, auth_audit.LOGIN_FAILURE, success=False, request=request,
            actor_username=body.username,
            detail={"username": body.username, "reason": "unknown_user"},
        )
        raise BusinessError(code=ErrorCode.AUTH_INVALID_CREDENTIALS)

    if _locked_seconds(user) > 0:
        raise _lockout_error(user)

    # 旧格式（password_salt 为 NULL）不再校验，直接拒；只有 PBKDF2 口令可登录
    if user.password_salt is None:
        _reject_legacy_format(user)

    if not secrets.compare_digest(user.password_hash, _hash_password(body.password, user.password_salt)):
        locked = _record_login_failure(db, user, request)
        if locked:
            raise _lockout_error(user)
        raise BusinessError(code=ErrorCode.AUTH_INVALID_CREDENTIALS)

    # 停用判定放在口令校验之后：先验口令，避免 403/401 差异被用来枚举用户名。
    if not user.is_active:
        raise BusinessError(code=ErrorCode.AUTH_ACCOUNT_DISABLED)

    _purge_expired_tokens(db)
    return _issue_session(db, user, request)


@router.post("/api/auth/auto-login", response_model=LoginResponse)
def auto_login(body: AutoLoginSetupRequest, request: Request,
               db: Session = Depends(get_db)):
    """首次初始化：仅当库里没有任何管理员时可用。
    自动创建默认账本 + admin 账号，口令取 AUTO_LOGIN_PASSWORD 环境变量；
    没配该变量即拒绝建号——猜一个口令写进哈希，等于给任何知道这条路径的人留门。
    纳税人类型与城建税档次由请求显式携带，不落默认值。
    已存在管理员时与 register 走同一判据，永久拒绝。"""
    begin_immediate(db)
    if _admin_exists(db):
        raise BusinessError(code=ErrorCode.AUTH_REGISTRATION_CLOSED)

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
        failed_login_count=0,
        must_change_password=False,
        password_changed_at=_now(),
    )
    db.add(user)
    db.flush()
    db.add(UserAccount(user_id=user.id, account_id=acct.id,
                       granted_by="system:auto-login"))
    return _issue_session(db, user, request)


@router.post("/api/auth/refresh", response_model=RefreshResponse)
def refresh_token(body: RefreshRequest, db: Session = Depends(get_db)):
    """刷新令牌：每次使用都轮换，旧 refresh 立即失效。"""
    begin_immediate(db)
    refresh_hash = hashlib.sha256(body.refresh_token.encode()).hexdigest()
    now = _now()
    row = db.query(models.UserToken).filter(
        models.UserToken.refresh_token_hash == refresh_hash,
        models.UserToken.refresh_expires_at > now,
        models.UserToken.restore_epoch == get_restore_epoch(),
        models.UserToken.session_uid.is_not(None),
    ).first()
    if row is None:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)

    user = db.query(models.User).filter(models.User.id == row.user_id, models.User.is_active == True).first()
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)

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
def change_password(body: ChangePasswordRequest, request: Request,
                    db: Session = Depends(get_db),
                    authorization: str = Header("", alias="Authorization")):
    begin_immediate(db)
    user = _resolve_user(authorization, db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)

    # 验证旧密码：只支持 PBKDF2 格式，旧格式一律拒
    if user.password_salt is None:
        _reject_legacy_format(user)

    if not secrets.compare_digest(user.password_hash, _hash_password(body.old_password, user.password_salt)):
        raise BusinessError(code=ErrorCode.AUTH_OLD_PASSWORD_INCORRECT)

    if secrets.compare_digest(_hash_password(body.new_password, user.password_salt), user.password_hash):
        raise BusinessError(code=ErrorCode.AUTH_PASSWORD_UNCHANGED)

    # 换新盐 + 新哈希；强制改密标记清除
    user.password_salt = _generate_salt()
    user.password_hash = _hash_password(body.new_password, user.password_salt)
    user.password_changed_at = _now()
    user.must_change_password = False
    user.failed_login_count = 0
    user.locked_until = None
    # 使该用户所有 token 失效
    _revoke_user_tokens(db, user.id)
    auth_audit.record(db, auth_audit.PASSWORD_CHANGED, success=True, actor=user,
                      request=request, detail={"username": user.username})
    db.commit()

    return {"message": "密码修改成功，请重新登录"}


@router.get("/api/auth/me", response_model=UserInfoResponse)
def get_me(db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    user = _resolve_user(authorization, db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    return UserInfoResponse.model_validate(user)


def _require_admin(authorization: str, db: Session, *, writing=False) -> models.User:
    """用户管理仅限管理员；与实际管理读写共用同一真实事务。"""
    if writing:
        begin_immediate(db)
    else:
        conn = db.connection()
        if not conn.connection.dbapi_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")
    user = _resolve_user(authorization, db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if user.role != UserRole.ADMIN:
        raise BusinessError(code=ErrorCode.AUTH_USER_MANAGE_FORBIDDEN)
    if user.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    return user


@router.post("/api/auth/users", response_model=UserCreatedResponse)
def create_user(body: CreateUserRequest, request: Request,
                db: Session = Depends(get_db),
                authorization: str = Header("", alias="Authorization")):
    """管理员建号：新号挂建号管理员的账本、角色固定 'user'，首次登录必须改密。"""
    admin = _require_admin(authorization, db, writing=True)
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
        failed_login_count=0,
        must_change_password=True,
        password_changed_at=_now(),
    )
    db.add(user)
    db.flush()
    db.add(UserAccount(user_id=user.id, account_id=admin.account_id,
                       granted_by=admin.username))
    auth_audit.record(db, auth_audit.USER_CREATED, success=True, actor=admin,
                      request=request, account_id=admin.account_id,
                      detail={"username": user.username, "role": user.role,
                              "must_change_password": bool(user.must_change_password)})
    db.commit()

    return UserCreatedResponse.model_validate(user)


@router.get("/api/auth/users", response_model=UserListResponse)
def list_users(db: Session = Depends(get_db),
               authorization: str = Header("", alias="Authorization")):
    _require_admin(authorization, db)
    rows = db.query(models.User).order_by(models.User.id).all()
    return UserListResponse(users=[UserListItem.model_validate(u) for u in rows])


def _get_user_or_404(db: Session, user_id: int) -> models.User:
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_USER_NOT_FOUND)
    return user


def _revoke_user_tokens(db: Session, user_id: int) -> None:
    _delete_token_sessions(db, models.UserToken.user_id == user_id)


@router.post("/api/auth/users/{user_id}/reset-password", response_model=ResetPasswordResponse)
def admin_reset_password(user_id: int, body: ResetPasswordRequest, request: Request,
                         db: Session = Depends(get_db),
                         authorization: str = Header("", alias="Authorization")):
    """管理员重置他人密码：可自带新密码，也可由服务端生成一次性临时密码。

    重置后该用户全部会话立即失效，下次登录必须先改密。
    自己的密码请走 /api/auth/change-password，避免误操作把自己锁在外面。
    """
    admin = _require_admin(authorization, db, writing=True)
    target = _get_user_or_404(db, user_id)
    if target.id == admin.id:
        raise BusinessError(code=ErrorCode.AUTH_CANNOT_RESET_SELF)

    temporary = body.new_password or _generate_temporary_password()
    salt = _generate_salt()
    target.password_salt = salt
    target.password_hash = _hash_password(temporary, salt)
    target.password_changed_at = _now()
    target.must_change_password = True
    target.failed_login_count = 0
    target.locked_until = None
    _revoke_user_tokens(db, target.id)
    auth_audit.record(db, auth_audit.PASSWORD_RESET, success=True, actor=admin,
                      request=request, account_id=target.account_id,
                      detail={"username": target.username, "user_id": target.id,
                              "must_change_password": True})
    db.commit()

    return ResetPasswordResponse(username=target.username, temporary_password=temporary,
                                 must_change_password=True)


@router.post("/api/auth/users/{user_id}/status", response_model=UserListItem)
def set_user_status(user_id: int, body: SetUserStatusRequest, request: Request,
                    db: Session = Depends(get_db),
                    authorization: str = Header("", alias="Authorization")):
    """启用/停用账号。停用立即吊销该用户全部会话；不能停用自己或最后一个管理员。"""
    admin = _require_admin(authorization, db, writing=True)
    target = _get_user_or_404(db, user_id)
    if not body.is_active:
        if target.id == admin.id:
            raise BusinessError(code=ErrorCode.AUTH_CANNOT_DISABLE_SELF)
        if target.role == UserRole.ADMIN and target.is_active:
            # 判定在服务层：先拿写锁再数，避免两个管理员并发互停双双放行。
            target = disable_admin_guarded(db, user_id)
        _revoke_user_tokens(db, target.id)
    target.is_active = body.is_active
    if body.is_active:
        target.failed_login_count = 0
        target.locked_until = None
    auth_audit.record(db, auth_audit.USER_STATUS_CHANGED, success=True, actor=admin,
                      request=request, account_id=target.account_id,
                      detail={"username": target.username, "user_id": target.id,
                              "is_active": bool(body.is_active)})
    db.commit()
    return UserListItem.model_validate(target)


@router.post("/api/auth/users/{user_id}/unlock", response_model=UserListItem)
def unlock_user(user_id: int, request: Request, db: Session = Depends(get_db),
                authorization: str = Header("", alias="Authorization")):
    """管理员解锁：清空失败计数与锁定截止时间。"""
    admin = _require_admin(authorization, db, writing=True)
    target = _get_user_or_404(db, user_id)
    target.failed_login_count = 0
    target.locked_until = None
    auth_audit.record(db, auth_audit.USER_UNLOCKED, success=True, actor=admin,
                      request=request, account_id=target.account_id,
                      detail={"username": target.username, "user_id": target.id})
    db.commit()
    return UserListItem.model_validate(target)


@router.post("/api/auth/logout", response_model=LogoutResponse)
def logout(request: Request, db: Session = Depends(get_db),
           authorization: str = Header("", alias="Authorization")):
    """退出登录：幂等。令牌已失效（如改密后已吊销）也返回成功，前端不必处理二次报错。"""
    begin_immediate(db)
    user = _resolve_user(authorization, db)
    if user is None:
        return LogoutResponse(message="已退出登录")
    # 仅清除当前会话 token，不影响其他设备
    token = authorization[7:]
    current_hash = hashlib.sha256(token.encode()).hexdigest()
    _delete_token_sessions(db, (models.UserToken.access_token_hash == current_hash)
                           & (models.UserToken.restore_epoch == get_restore_epoch()))
    _purge_expired_tokens(db)
    auth_audit.record(db, auth_audit.LOGOUT, success=True, actor=user,
                      request=request, detail={"username": user.username})
    db.commit()
    return LogoutResponse(message="已退出登录")


@router.get("/api/auth/audit-logs")
def list_audit_logs(page: int = Query(1, ge=1),
                    page_size: int = Query(20, ge=1, le=200),
                    event_type: str | None = Query(None, max_length=40),
                    username: str | None = Query(None, max_length=50),
                    account_id: int | None = Query(None),
                    success: bool | None = Query(None),
                    start: datetime | None = Query(None),
                    end: datetime | None = Query(None),
                    db: Session = Depends(get_db),
                    authorization: str = Header("", alias="Authorization")):
    """认证审计查询：只给管理员，按时间倒序分页。"""
    _require_admin(authorization, db)
    query = db.query(models.AuthAuditLog)
    if event_type:
        query = query.filter(models.AuthAuditLog.event_type == event_type)
    if username:
        query = query.filter(models.AuthAuditLog.actor_username == username)
    if account_id is not None:
        query = query.filter(models.AuthAuditLog.account_id == account_id)
    if success is not None:
        query = query.filter(models.AuthAuditLog.success == success)
    if start is not None:
        query = query.filter(models.AuthAuditLog.created_at >= start)
    if end is not None:
        query = query.filter(models.AuthAuditLog.created_at <= end)

    total = query.count()
    rows = (query.order_by(models.AuthAuditLog.created_at.desc(),
                           models.AuthAuditLog.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    items = [{
        "id": row.id,
        "event_type": row.event_type,
        "success": bool(row.success),
        "actor_user_id": row.actor_user_id,
        "actor_username": row.actor_username,
        "account_id": row.account_id,
        "source_ip": row.source_ip,
        "user_agent": row.user_agent,
        "detail": row.detail,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    } for row in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _resolve_user(authorization: str, db: Session) -> models.User | None:
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:]
    return get_user_from_token(token, db)
