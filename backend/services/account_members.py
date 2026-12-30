"""账本成员授权：管理员专属，权限判定与自锁保护都收在服务层。

三个入口（查看/授予/撤销）共用这里的规则，路由只负责解析身份与事务边界：
- 非管理员一律 ADMIN_REQUIRED（与 AuthGuard 对 /members 的判定同码）；
- 授予幂等，首次授予写 ACCOUNT_GRANTED；
- 撤销先过“最后一个账本”“最后一个可用管理员”两道门，再写 ACCOUNT_REVOKED；
- 撤销默认账本时改为仍获准的账，其他账套的合法登录或设备授予不受影响。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text

import models
from enums import UserRole
from errors import BusinessError, ErrorCode
from services import auth_audit
from services.auth_policy import active_admin_count
from uow import begin_immediate


def require_admin(actor) -> models.User:
    if actor is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if actor.role != UserRole.ADMIN:
        raise BusinessError(code=ErrorCode.ADMIN_REQUIRED)
    if actor.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    return actor


def _get_account(db, account_id: int) -> models.Account:
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    return account


def _get_user(db, user_id: int) -> models.User:
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_USER_NOT_FOUND,
                            data={"user_id": user_id})
    return user


def _get_membership(db, account_id: int, user_id: int) -> models.UserAccount:
    member = db.query(models.UserAccount).filter(
        models.UserAccount.account_id == account_id,
        models.UserAccount.user_id == user_id,
    ).first()
    if member is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_MEMBER_NOT_FOUND,
                            data={"account_id": account_id, "user_id": user_id})
    return member


def _payload(member: models.UserAccount, user: models.User) -> dict:
    return {
        "user_id": user.id,
        "username": user.username,
        "role": user.role,
        "granted_by": member.granted_by,
        "created_at": member.created_at.isoformat() if member.created_at else None,
    }


def list_members(db, account_id: int, actor) -> list[dict]:
    require_admin(actor)
    _get_account(db, account_id)
    rows = (
        db.query(models.UserAccount, models.User)
        .join(models.User, models.User.id == models.UserAccount.user_id)
        .filter(models.UserAccount.account_id == account_id)
        .order_by(models.UserAccount.id)
        .all()
    )
    return [_payload(member, user) for member, user in rows]


def grant_member(db, account_id: int, user_id: int, actor) -> tuple[dict, dict | None]:
    """授予成员；已存在时原样返回，不重复写审计。

    先拿写锁再查重：并发重复授予否则会双双通过查重、撞唯一约束报 500。
    """
    require_admin(actor)
    begin_immediate(db)
    _get_account(db, account_id)
    target = _get_user(db, user_id)

    existing = db.query(models.UserAccount).filter(
        models.UserAccount.account_id == account_id,
        models.UserAccount.user_id == user_id,
    ).first()
    if existing is not None:
        return _payload(existing, target), None

    previously_revoked = db.execute(text(
        "SELECT 1 FROM auth_audit_logs WHERE event_type=:event AND account_id=:account "
        "AND CASE WHEN json_valid(detail) THEN json_extract(detail,'$.user_id') END=:user LIMIT 1"
    ), {"event": auth_audit.ACCOUNT_REVOKED, "account": account_id, "user": user_id}).first() is not None
    member = models.UserAccount(user_id=user_id, account_id=account_id,
                                granted_by=actor.username, must_prove_grant=previously_revoked)
    db.add(member)
    db.flush()
    return _payload(member, target), {"user_id": target.id, "username": target.username,
                                       "granted_by": actor.username}


def revoke_member(db, account_id: int, user_id: int, actor) -> dict:
    """撤销成员；守卫顺序：存在性 → 最后一个账本 → 最后一个可用管理员 → 默认账本改写。

    守卫与删除放在同一个写事务里：两个管理员并发互撤，或同时撤掉同一用户的两个
    账本时，若先各自读到旧计数再写，就会双双放行，把用户撤成零成员。
    """
    require_admin(actor)
    begin_immediate(db)
    account = _get_account(db, account_id)
    target = _get_user(db, user_id)
    member = _get_membership(db, account_id, user_id)

    membership_count = db.query(models.UserAccount).filter(
        models.UserAccount.user_id == target.id).count()
    if membership_count <= 1:
        raise BusinessError(code=ErrorCode.ACCOUNT_LAST_MEMBERSHIP_PROTECTED,
                            data={"account_id": account_id, "user_id": target.id})

    if (target.role == UserRole.ADMIN and target.is_active
            and active_admin_count(db, exclude_user_id=target.id) == 0):
        raise BusinessError(code=ErrorCode.AUTH_LAST_ADMIN_PROTECTED,
                            data={"account_id": account_id, "user_id": target.id})

    default_moved = target.account_id == account_id
    new_default_account_id = None
    if default_moved:
        new_default_account_id = remaining_default_account_id(db, account_id, target.id)
        target.account_id = new_default_account_id
    # 只撤这一个用户在本账套的设备授予和页面提示；凭证、原申请、既有审计不删除。
    # 持久的本次成员代际消失，旧申请/旧审批以后即便重新授予也不再有效。
    devices, contexts = membership_revocation_rows(db, account, target.id)
    now = datetime.now()
    for grant in devices:
        grant.revoked_at = now
        grant.code_hash = None
        grant.access_hash = None
        grant.access_expires_at = None
    for context in contexts:
        db.delete(context)
    db.delete(member)
    return {
        "account_id": account_id,
        "user_id": target.id,
        "username": target.username,
        "default_account_moved": default_moved,
        "new_default_account_id": new_default_account_id,
    }


def membership_revocation_rows(db, account: models.Account, user_id: int):
    """成员变更合同和执行共用同一个精确目标，不碰任何其他用户或账套。"""
    devices = db.query(models.McpDeviceGrant).filter_by(user_id=user_id, scoped_account_id=account.id,
        ledger_uid=account.ledger_uid, revoked_at=None).all()
    contexts = db.query(models.UserViewContext).filter_by(authenticated_user_id=user_id,
        viewed_account_id=account.id, ledger_uid=account.ledger_uid).all()
    return devices, contexts


def remaining_default_account_id(db, current_account_id: int, user_id: int) -> int:
    """从真实仍受权的账套关系读取，不让失效数字号成为默认账。"""
    remaining = db.query(models.UserAccount.account_id).join(
        models.Account, models.Account.id == models.UserAccount.account_id
    ).filter(models.UserAccount.user_id == user_id,
             models.UserAccount.account_id != current_account_id).order_by(models.UserAccount.id).first()
    if remaining is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_LAST_MEMBERSHIP_PROTECTED,
                            data={"account_id": current_account_id, "user_id": user_id})
    return remaining[0]
