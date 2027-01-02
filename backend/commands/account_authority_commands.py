"""管理员在真实指定账套上变更生命周期、撤销或授予单一成员。"""
from dataclasses import dataclass

import models
from commands.base import Command, CommandHandler, NO_BUSINESS_DATE, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_account_authority import (
    GRANT_MEMBER_IMPACT, LIFECYCLE_IMPACT, REVOKE_MEMBER_IMPACT, RETIRE_ACCOUNT_IMPACT,
)
from errors import BusinessError, ErrorCode
from ledger_authority import current_ledger_authority, require_account_admin, require_account_lifecycle_result
from schemas.account import AccountLifecycleChange, AccountOut, AccountRetirementRequest
from services import account_members, auth_audit


def _administrator(db, cmd):
    scope = require_account_admin(db, account_id=cmd.account_id, write=True)
    actor = db.get(models.User, scope.authenticated_user_id)
    if actor is None or cmd.operator != actor.username:
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    return actor


def _validate_admin_actor(cmd, db):
    _administrator(db, cmd)


def _validate_member_target(cmd, db):
    if type(cmd.user_id) is not int or cmd.user_id <= 0 or db.get(models.User, cmd.user_id) is None:
        raise BusinessError(code=ErrorCode.AUTH_USER_NOT_FOUND, data={"user_id": cmd.user_id})


def _validate_lifecycle(cmd, db):
    book = db.get(models.Account, cmd.account_id)
    if cmd.data.state == "active" and book.lifecycle_state != "active" and not cmd.data.confirm_reenable:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "重新启用账套须由管理员明确确认。"})
    if book.lifecycle_state == "archived" and cmd.data.state == "disabled":
        raise BusinessError(code=ErrorCode.LEDGER_READ_ONLY)


def _lifecycle_audit(cmd, db, result):
    original = current_ledger_authority()
    if result.lifecycle_revision == original.lifecycle_revision:
        return ()
    return (AuditRecord("update", "account", result.id, f"账套状态：{cmd.data.state}；{cmd.data.reason}"),)


def _member_audit(cmd, db, result):
    pending = db.info.pop("_account_member_auth_audit", None)
    if pending is None:
        return ()  # 只有真实授予前已存在的关系是无改动；实际影响核验拒绝缺审计的任何变动。
    event, actor, details = pending
    if details["user_id"] != cmd.user_id or actor.username != cmd.operator:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "成员操作与同次审计不一致"})
    auth_audit.record(db, event, success=True, actor=actor, account_id=cmd.account_id,
                      source_ip=cmd.source_ip, user_agent=cmd.user_agent, detail=details)
    return ()  # 认证审计唯一写入点；不再写第二份业务日志。


def _validate_retirement(cmd, db):
    from crud.base import validate_empty_account_retirement

    proof = current_ledger_authority()
    if proof is None or not proof.retirement_control or cmd.data.confirm_retirement is not True:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "请明确确认永久注销空账。"})
    validate_empty_account_retirement(db, db.get(models.Account, cmd.account_id))


@dataclass
class SetAccountLifecycle(Command):
    business_date_field = NO_BUSINESS_DATE  # 只改账套权限代际，不登记会计事实
    data: AccountLifecycleChange
    contract = CommandContract(
        validation=(ValidationCheck("actual_ledger_admin", _validate_admin_actor),
                    ValidationCheck("allowed_lifecycle_transition", _validate_lifecycle)),
        audit=_lifecycle_audit, impact=LIFECYCLE_IMPACT,
    )


@register(SetAccountLifecycle)
class SetAccountLifecycleHandler(CommandHandler):
    def handle(self, cmd, db):
        account = db.get(models.Account, cmd.account_id)
        if account.lifecycle_state != cmd.data.state:
            account.lifecycle_state = cmd.data.state
            account.lifecycle_revision += 1
        return AccountOut.model_validate(account).model_copy(update={"membership_generation": "workspace_admin"})


def recheck_lifecycle_transition(db, cmd, before, result):
    """提交前针对这一种生命周期命令验真实一步变化，普通命令永远要求原代际不变。"""
    from ledger_authority import normalize_ledger_scope
    from dataclasses import replace

    if type(cmd) is not SetAccountLifecycle or not isinstance(result, AccountOut):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    if (result.id != before.account_id or result.ledger_uid != before.ledger_uid
            or result.lifecycle_state != cmd.data.state):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    actual = normalize_ledger_scope(require_account_lifecycle_result(db, account_id=before.account_id,
                                                               revision=result.lifecycle_revision))
    if replace(actual, lifecycle_revision=before.lifecycle_revision) != before:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return before


@dataclass(kw_only=True)
class GrantAccountMember(Command):
    business_date_field = NO_BUSINESS_DATE  # 只改授权关系及认证审计
    user_id: int
    source_ip: str | None = None
    user_agent: str | None = None
    contract = CommandContract(
        validation=(ValidationCheck("actual_ledger_admin", _validate_admin_actor),
                    ValidationCheck("actual_member_user", _validate_member_target)),
        audit=_member_audit, impact=GRANT_MEMBER_IMPACT,
    )


@register(GrantAccountMember)
class GrantAccountMemberHandler(CommandHandler):
    def handle(self, cmd, db):
        actor = _administrator(db, cmd)
        payload, audit = account_members.grant_member(db, cmd.account_id, cmd.user_id, actor)
        if audit is not None:
            db.info["_account_member_auth_audit"] = (auth_audit.ACCOUNT_GRANTED, actor, audit)
        return payload


@dataclass(kw_only=True)
class RevokeAccountMember(Command):
    business_date_field = NO_BUSINESS_DATE  # 只改目标用户权限；不改账务或其他用户会话
    user_id: int
    source_ip: str | None = None
    user_agent: str | None = None
    contract = CommandContract(
        validation=(ValidationCheck("actual_ledger_admin", _validate_admin_actor),
                    ValidationCheck("actual_member_user", _validate_member_target)),
        audit=_member_audit, impact=REVOKE_MEMBER_IMPACT,
    )


@register(RevokeAccountMember)
class RevokeAccountMemberHandler(CommandHandler):
    def handle(self, cmd, db):
        actor = _administrator(db, cmd)
        payload = account_members.revoke_member(db, cmd.account_id, cmd.user_id, actor)
        audit = {key: payload[key] for key in ("user_id", "username", "default_account_moved", "new_default_account_id")}
        db.info["_account_member_auth_audit"] = (auth_audit.ACCOUNT_REVOKED, actor, audit)
        return payload


@dataclass
class RetireEmptyAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 注销只登记永久权限墓碑和操作审计
    data: AccountRetirementRequest
    contract = CommandContract(
        validation=(ValidationCheck("actual_ledger_admin", _validate_admin_actor),
                    ValidationCheck("affirmed_retirement_and_zero_business", _validate_retirement)),
        audit=lambda cmd, db, result: (AuditRecord("delete", "account", result["account_id"],
                                                  f"永久注销空账：{cmd.data.reason}"),),
        impact=RETIRE_ACCOUNT_IMPACT,
    )


@register(RetireEmptyAccount)
class RetireEmptyAccountHandler(CommandHandler):
    def handle(self, cmd, db):
        from datetime import datetime
        account = db.get(models.Account, cmd.account_id)
        db.add(models.DeletedLedgerIdentity(ledger_uid=account.ledger_uid, account_id=account.id,
                                            deleted_at=datetime.now()))
        return {"message": "空账已注销，不可恢复", "account_id": account.id, "retired": True}


def recheck_account_retirement(db, cmd, before, result):
    """实际注销落点只允许同一独立事务的同一管理员验证；不恢复任何业务权限。"""
    from ledger_authority import normalize_ledger_scope
    from ledger_authority import require_account_retirement_result

    if (type(cmd) is not RetireEmptyAccount or result.get("account_id") != before.account_id
            or result.get("retired") is not True):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    actual = require_account_retirement_result(db, account_id=before.account_id)
    if normalize_ledger_scope(actual) != before:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return before
