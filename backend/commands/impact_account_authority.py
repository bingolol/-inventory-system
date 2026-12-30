"""成员及账套控制：在共同实际事务逐行证明目标和同事务审计。"""
import json

import models
from commands.impact_contract import (
    ImpactContractError, ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from ledger_authority import require_account_admin, valid_membership_generation
from services import account_members, auth_audit


def _admin_scope(cmd, db, scope):
    authority = require_account_admin(db, account_id=scope.account_id, write=True)
    if str(authority.authenticated_user_id) != scope.authenticated_user_id:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)


def _plan(cmd, scope, permits, slots):
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.MASTER_DATA, frozenset(),
                      tuple(permits), frozenset(slots),
                      no_financial_effect_reason="只变更管理员已核实的账套状态或一个成员授权，不登记账务事实")


def _lifecycle_plan(cmd, db, scope):
    _admin_scope(cmd, db, scope)
    book = db.get(models.Account, scope.account_id)
    if book.lifecycle_state == cmd.data.state:
        return _plan(cmd, scope, (), ("account",))
    account = RowRef("accounts", book.id)
    return _plan(cmd, scope, (
        WritePermit("advance_lifecycle_once", "accounts", Operation.UPDATE, WriteRole.MASTER,
                    row_refs=frozenset({account}), fields=frozenset({"lifecycle_state", "lifecycle_revision"}),
                    expected_attrs=(("old_state", book.lifecycle_state), ("old_revision", scope.lifecycle_revision),
                                    ("state", cmd.data.state), ("revision", scope.lifecycle_revision + 1)),
                    min_count=1, max_count=1),
        WritePermit("actual_lifecycle_operation", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_refs=frozenset({account}),
                    expected_attrs=(("detail", f"账套状态：{cmd.data.state}；{cmd.data.reason}"),),
                    min_count=1, max_count=1),
        WritePermit("lifecycle_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_refs=frozenset({account}), min_count=0, max_count=1),
    ), ("account",))


def _lifecycle_result(cmd, db, result, scope):
    book = db.get(models.Account, scope.account_id)
    valid = bool(book and book.ledger_uid == scope.ledger_uid == result.ledger_uid
                 and book.id == result.id == scope.account_id and book.lifecycle_state == result.lifecycle_state == cmd.data.state
                 and book.lifecycle_revision == result.lifecycle_revision
                 and book.lifecycle_revision in (scope.lifecycle_revision, scope.lifecycle_revision + 1))
    return (ResultProof("account", RowRef("accounts", scope.account_id), scope, True, verified=valid),)


def _lifecycle_observe(db, records, scope):
    account = RowRef("accounts", scope.account_id)
    actor = db.get(models.User, int(scope.authenticated_user_id))
    writes, errors = [], []
    for rec in records:
        table, operation, identity = rec.get("table"), rec.get("operation"), rec.get("row_id")
        before, after = rec.get("before", {}), rec.get("after", {})
        if type(identity) is not int or identity <= 0 or operation not in ("insert", "update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        row, role, attrs, valid = RowRef(table, identity), WriteRole.MASTER, (), False
        if row == account and operation == "update":
            valid = before.get("ledger_uid") == after.get("ledger_uid") == scope.ledger_uid
            attrs = (("old_state", before.get("lifecycle_state")), ("old_revision", before.get("lifecycle_revision")),
                     ("state", after.get("lifecycle_state")), ("revision", after.get("lifecycle_revision")))
        elif operation == "insert" and table in {"operation_logs", "audit_logs"}:
            role = WriteRole.AUDIT
            if table == "operation_logs":
                saved = db.get(models.OperationLog, identity)
                valid = bool(saved and saved.account_id == saved.entity_id == scope.account_id
                             and saved.operation == "update" and saved.entity_type == "account"
                             and saved.operator == actor.username)
                attrs = (("detail", saved.detail if saved else None),)
            else:
                saved = db.get(models.AuditLog, identity)
                valid = bool(saved and saved.account_id == saved.entity_id == scope.account_id
                             and saved.action == "update" and saved.entity_type == "accounts"
                             and saved.operator == actor.username)
        if not valid:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        writes.append(ObservedWrite(table, row, Operation(operation), role, scope,
                      changed_fields=rec["changed_fields"], related=frozenset({account}), attributes=attrs))
    return tuple(writes), tuple(errors)


def _membership(db, aid, user_id):
    return db.query(models.UserAccount).filter_by(account_id=aid, user_id=user_id).one_or_none()


def _member_plan(cmd, db, scope, *, revoke):
    _admin_scope(cmd, db, scope)
    account = db.get(models.Account, scope.account_id)
    target = db.get(models.User, cmd.user_id)
    if target is None:
        raise BusinessError(code=ErrorCode.AUTH_USER_NOT_FOUND, data={"user_id": cmd.user_id})
    existing = _membership(db, account.id, target.id)
    user_ref = RowRef("users", target.id)
    book_ref = RowRef("accounts", account.id)
    owned = frozenset({book_ref, user_ref})
    if revoke and existing is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_MEMBER_NOT_FOUND,
                            data={"account_id": account.id, "user_id": target.id})
    if not revoke and existing is not None:
        return _plan(cmd, scope, (), ("account", "user", "member"))
    permits = [WritePermit("one_auth_audit", "auth_audit_logs", Operation.INSERT, WriteRole.AUDIT,
                           relation_refs=owned,
                           expected_attrs=(("event_type", auth_audit.ACCOUNT_REVOKED if revoke else auth_audit.ACCOUNT_GRANTED),),
                           min_count=1, max_count=1)]
    if not revoke:
        permits.append(WritePermit("one_new_membership", "user_accounts", Operation.INSERT, WriteRole.MASTER,
                                   result_slot="member", relation_refs=owned, min_count=1, max_count=1))
        return _plan(cmd, scope, permits, ("account", "user", "member"))
    permits.append(WritePermit("one_removed_membership", "user_accounts", Operation.DELETE, WriteRole.MASTER,
                               row_refs=frozenset({RowRef("user_accounts", existing.id)}),
                               relation_refs=owned, min_count=1, max_count=1))
    if target.account_id == account.id:
        remaining_id = account_members.remaining_default_account_id(db, account.id, target.id)
        permits.append(WritePermit("move_default_if_removed", "users", Operation.UPDATE, WriteRole.MASTER,
                                   row_refs=frozenset({user_ref}), relation_refs=owned, fields=frozenset({"account_id"}),
                                   expected_attrs=(("account_id", remaining_id),), min_count=1, max_count=1))
    devices, views = account_members.membership_revocation_rows(db, account, target.id)
    for grant in devices:
        permits.append(WritePermit("one_recalled_device:" + grant.id, "mcp_device_grants", Operation.UPDATE,
                                   WriteRole.MASTER, row_refs=frozenset({RowRef("mcp_device_grants", grant.id)}),
                                   relation_refs=owned,
                                   fields=frozenset({"revoked_at","code_hash","access_hash","access_expires_at"}),
                                   min_count=1, max_count=1))
    for view in views:
        permits.append(WritePermit("one_removed_view:" + view.session_uid, "user_view_contexts", Operation.DELETE,
                                   WriteRole.MASTER, row_refs=frozenset({RowRef("user_view_contexts", view.session_uid)}),
                                   relation_refs=owned, min_count=1, max_count=1))
    return _plan(cmd, scope, permits, ("account", "user"))


def _membership_result(cmd, db, result, scope, *, revoke):
    target = db.get(models.User, cmd.user_id)
    account = db.get(models.Account, scope.account_id)
    current = _membership(db, scope.account_id, cmd.user_id)
    valid = bool(account and account.ledger_uid == scope.ledger_uid and target
                 and result.get("user_id") == target.id and result.get("username") == target.username)
    if revoke:
        valid = bool(valid and current is None and result.get("account_id") == scope.account_id
                     and target.account_id != scope.account_id
                     and (not result.get("default_account_moved") or result.get("new_default_account_id") == target.account_id))
    else:
        valid = bool(valid and current and valid_membership_generation(current.grant_uid)
                     and result.get("role") == target.role)
    proofs = [ResultProof("account", RowRef("accounts", scope.account_id), scope, True, verified=valid),
              ResultProof("user", RowRef("users", cmd.user_id), scope, True, verified=valid)]
    if current is not None and not revoke:
        proofs.append(ResultProof("member", RowRef("user_accounts", current.id), scope, True, verified=valid))
    return tuple(proofs)


def _membership_observe(db, records, scope):
    writes, errors = [], []
    account = RowRef("accounts", scope.account_id)
    for rec in records:
        table, operation, identity = rec.get("table"), rec.get("operation"), rec.get("row_id")
        before, after = rec.get("before", {}), rec.get("after", {})
        if operation not in ("insert", "update", "delete"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        try:
            row = RowRef(table, identity)
        except ImpactContractError:
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        role, valid, target, attrs = WriteRole.MASTER, False, None, ()
        if table == "user_accounts" and operation in ("insert", "delete"):
            facts = after if operation == "insert" else before
            target = facts.get("user_id")
            valid = facts.get("account_id") == account.id and valid_membership_generation(facts.get("grant_uid"))
        elif table == "users" and operation == "update":
            target = identity
            new_default = after.get("account_id")
            valid = (before.get("account_id") == account.id and type(new_default) is int
                     and new_default != account.id and _membership(db, new_default, target) is not None)
            attrs = (("account_id", new_default),)
        elif table == "mcp_device_grants" and operation == "update":
            target = before.get("user_id")
            grant = db.get(models.McpDeviceGrant, identity)
            valid = bool(grant and target == grant.user_id and before.get("scoped_account_id") == grant.scoped_account_id == account.id
                         and before.get("ledger_uid") == grant.ledger_uid == scope.ledger_uid
                         and grant.revoked_at and grant.code_hash is None
                         and grant.access_hash is None and grant.access_expires_at is None)
        elif table == "user_view_contexts" and operation == "delete":
            target = before.get("authenticated_user_id")
            valid = (before.get("viewed_account_id") == account.id and before.get("ledger_uid") == scope.ledger_uid
                     and db.get(models.UserViewContext, identity) is None)
        elif table == "auth_audit_logs" and operation == "insert":
            role = WriteRole.AUDIT
            audit = db.get(models.AuthAuditLog, identity)
            try:
                target = json.loads(audit.detail)["user_id"] if audit else None
            except (TypeError, ValueError, KeyError):
                target = None
            valid = bool(audit and audit.account_id == account.id and audit.success
                         and str(audit.actor_user_id) == scope.authenticated_user_id)
            attrs = (("event_type", audit.event_type if audit else None),)
        if not valid or type(target) is not int or target <= 0:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        writes.append(ObservedWrite(table, row, Operation(operation), role, scope, changed_fields=rec["changed_fields"],
                      related=frozenset({account, RowRef("users", target)}), attributes=attrs))
    return tuple(writes), tuple(errors)


LIFECYCLE_IMPACT = ImpactDecl(_lifecycle_plan, _lifecycle_result, _lifecycle_observe)
GRANT_MEMBER_IMPACT = ImpactDecl(lambda cmd, db, scope: _member_plan(cmd, db, scope, revoke=False),
    lambda cmd, db, result, scope: _membership_result(cmd, db, result, scope, revoke=False), _membership_observe)
REVOKE_MEMBER_IMPACT = ImpactDecl(lambda cmd, db, scope: _member_plan(cmd, db, scope, revoke=True),
    lambda cmd, db, result, scope: _membership_result(cmd, db, result, scope, revoke=True), _membership_observe)


def _retirement_plan(cmd, db, scope):
    from ledger_authority import current_ledger_authority

    if not current_ledger_authority().retirement_control or cmd.data.confirm_retirement is not True:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "请明确确认永久注销空账。"})
    _admin_scope(cmd, db, scope)
    account_ref = RowRef("accounts", scope.account_id)
    return _plan(cmd, scope, (
        WritePermit("append_immutable_retirement_identity", "deleted_ledger_identities", Operation.INSERT,
                    WriteRole.MASTER, result_slot="retired", relation_refs=frozenset({account_ref}),
                    min_count=1, max_count=1),
        WritePermit("actual_retirement_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_refs=frozenset({account_ref}), min_count=1, max_count=1,
                    expected_attrs=(("detail", f"永久注销空账：{cmd.data.reason}"),)),
    ), ("account", "retired"))


def _retirement_result(cmd, db, result, scope):
    book = db.get(models.Account, scope.account_id)
    tombstone = db.get(models.DeletedLedgerIdentity, scope.ledger_uid)
    valid = bool(book and tombstone and book.id == tombstone.account_id == scope.account_id
                 and book.ledger_uid == tombstone.ledger_uid == scope.ledger_uid
                 and book.lifecycle_revision == scope.lifecycle_revision
                 and result.get("account_id") == scope.account_id and result.get("retired") is True)
    return (ResultProof("account", RowRef("accounts", scope.account_id), scope, True, verified=valid),
            ResultProof("retired", RowRef("deleted_ledger_identities", scope.ledger_uid), scope, True, verified=valid))


def _retirement_observe(db, records, scope):
    account = RowRef("accounts", scope.account_id)
    actor = db.get(models.User, int(scope.authenticated_user_id))
    writes, errors = [], []
    for rec in records:
        table, operation, identity = rec.get("table"), rec.get("operation"), rec.get("row_id")
        try:
            row = RowRef(table, identity)
        except ImpactContractError:
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        role, attrs, valid = WriteRole.MASTER, (), False
        if operation == "insert" and table == "deleted_ledger_identities":
            actual = db.get(models.DeletedLedgerIdentity, identity)
            valid = bool(actual and actual.ledger_uid == scope.ledger_uid and actual.account_id == scope.account_id
                         and rec["after"].get("account_id") == scope.account_id)
        elif operation == "insert" and table == "operation_logs":
            role = WriteRole.AUDIT
            saved = db.get(models.OperationLog, identity)
            valid = bool(saved and saved.account_id == saved.entity_id == scope.account_id
                         and saved.operation == "delete" and saved.entity_type == "account"
                         and saved.business_source is None and saved.operator == actor.username)
            attrs = (("detail", saved.detail if saved else None),)
        if not valid:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        writes.append(ObservedWrite(table, row, Operation.INSERT, role, scope, related=frozenset({account}),
                                    changed_fields=rec["changed_fields"], attributes=attrs))
    return tuple(writes), tuple(errors)


RETIRE_ACCOUNT_IMPACT = ImpactDecl(_retirement_plan, _retirement_result, _retirement_observe)
