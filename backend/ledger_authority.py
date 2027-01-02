"""授权不能从操作者标签、显示名、默认账套或任意客户端账套字段推断。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib

from errors import BusinessError, ErrorCode
from domain.workspace_scope import LedgerScope, WorkspaceScope
from instance_identity import get_runtime_identity
from ledger_identity import retirement_absence_sql, valid_ledger_uid


@dataclass(frozen=True, slots=True)
class LedgerAuthority:
    account_id: int
    ledger_uid: str
    workspace_id: str
    instance_id: str
    restore_epoch: str
    access_fingerprint: str = field(repr=False)
    admin_only: bool = False
    lifecycle_control: bool = False
    read_only: bool = False
    lifecycle_revision: int | None = None
    session_kind: str = "browser"
    membership_generation: str | None = None
    check_client_grant: bool = False
    retirement_control: bool = False


@dataclass(frozen=True, slots=True)
class AuthorizedLedger:
    account_id: int
    ledger_uid: str
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: int
    session_uid: str
    gl_ledger_id: int | None
    lifecycle_revision: int
    session_kind: str = "browser"
    parent_session_uid: str | None = None
    membership_generation: str = ""
    membership_header_required: bool = False


@dataclass(frozen=True, slots=True)
class WorkspaceAuthority:
    workspace_id: str
    instance_id: str
    restore_epoch: str
    access_fingerprint: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AuthorizedWorkspace:
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: int
    session_uid: str
    role: str


_workspace_authority = ContextVar("verified_workspace_authority", default=None)


@contextmanager
def workspace_authority_scope(authority: WorkspaceAuthority):
    marker = _workspace_authority.set(authority)
    try:
        yield
    finally:
        _workspace_authority.reset(marker)


def bind_workspace_authority(instance_id: str, access_token: str) -> WorkspaceAuthority:
    identity = get_runtime_identity()
    epoch = identity.get("restore_epoch")
    if not valid_ledger_uid(epoch) or instance_id != identity["instance_id"]:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    if not access_token:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    return WorkspaceAuthority(identity["workspace_id"], instance_id, epoch,
                              hashlib.sha256(access_token.encode()).hexdigest())


def require_authorized_workspace(db, *, write=False, admin_only=True, check_password=False,
                                 read_snapshot=False) -> AuthorizedWorkspace:
    proof = _workspace_authority.get()
    if proof is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    identity = get_runtime_identity()
    if (proof.workspace_id, proof.instance_id, proof.restore_epoch) != (
            identity["workspace_id"], identity["instance_id"], identity.get("restore_epoch")):
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    if write:
        from uow import begin_immediate
        begin_immediate(db)
    conn = db.connection()
    if read_snapshot and conn.dialect.name == "sqlite" and not conn.connection.dbapi_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
    found = conn.exec_driver_sql(
        "SELECT u.id,u.role,u.must_change_password,t.session_uid FROM user_tokens t "
        "JOIN users u ON u.id=t.user_id WHERE t.access_token_hash=? "
        "AND t.access_expires_at>? AND t.restore_epoch=? AND u.is_active=1",
        (proof.access_fingerprint, datetime.now().isoformat(sep=" "), proof.restore_epoch),
    ).fetchone()
    if found is None or not valid_ledger_uid(found[3]):
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if admin_only and found[1] != "admin":
        raise BusinessError(code=ErrorCode.ADMIN_REQUIRED)
    if (write or check_password) and found[2]:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    return AuthorizedWorkspace(proof.workspace_id, proof.instance_id, proof.restore_epoch,
                               found[0], found[3], found[1])


def read_ledger_from_verified_workspace(db, workspace: AuthorizedWorkspace, *, account_id: int,
                                        ledger_uid: str, lifecycle_revision: int) -> AuthorizedLedger:
    """经已认证工作区只读发现，转验确切已有永久账归属，不自动选账。"""
    raw = _workspace_authority.get()
    if raw is None or (workspace.workspace_id, workspace.instance_id, workspace.restore_epoch) != (
            raw.workspace_id, raw.instance_id, raw.restore_epoch):
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    proof = LedgerAuthority(account_id, ledger_uid, raw.workspace_id, raw.instance_id,
                            raw.restore_epoch, raw.access_fingerprint, read_only=True,
                            lifecycle_revision=lifecycle_revision)
    with ledger_authority_scope(proof):
        checked = require_authorized_ledger(db, account_id=account_id, authority=proof)
    if (checked.authenticated_user_id, checked.session_uid) != (workspace.authenticated_user_id, workspace.session_uid):
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    return checked


_current_authority = ContextVar("verified_account_authority", default=None)


@contextmanager
def ledger_authority_scope(authority: LedgerAuthority):
    marker = _current_authority.set(authority)
    try:
        yield
    finally:
        _current_authority.reset(marker)


def current_ledger_authority() -> LedgerAuthority | None:
    return _current_authority.get()


def bind_ledger_authority(account_id: int, ledger_uid: str, instance_id: str, access_token: str, *,
                          admin_only=False, lifecycle_control=False, read_only=False,
                          lifecycle_revision=None, membership_generation=None, check_client_grant=False,
                          retirement_control=False) -> LedgerAuthority:
    """适配器使用实际认证传输凭证构造待校验声明；此函数不授予成功证明。"""
    identity = get_runtime_identity()
    epoch = identity.get("restore_epoch")
    if not valid_ledger_uid(epoch) or instance_id != identity["instance_id"]:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    if type(account_id) is not int or account_id <= 0 or not valid_ledger_uid(ledger_uid):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    if not isinstance(access_token, str) or not access_token:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if membership_generation is not None and not valid_membership_generation(membership_generation):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return LedgerAuthority(account_id, ledger_uid, identity["workspace_id"], instance_id, epoch,
                           hashlib.sha256(access_token.encode()).hexdigest(), admin_only, lifecycle_control,
                           read_only, lifecycle_revision, membership_generation=membership_generation,
                           check_client_grant=check_client_grant, retirement_control=retirement_control)


def bind_mcp_ledger_authority(account_id: int, ledger_uid: str, instance_id: str, access_token: str, *,
                              read_only: bool, lifecycle_revision: int) -> LedgerAuthority:
    """设备token仅由已配对本地MCP使用；普通HTTP传输仍只接受实际网页登录。"""
    proof = bind_ledger_authority(account_id, ledger_uid, instance_id, access_token,
                                 read_only=read_only, lifecycle_revision=lifecycle_revision)
    return replace(proof, session_kind="mcp_device")


def _membership_generation_sql(target_account_sql: str) -> str:
    """固定SQL片段：管理员范围独立，普通成员权限以不可复用的实际授予为准。"""
    return ("CASE WHEN u.role='admin' THEN 'workspace_admin' ELSE "
            "(SELECT m.grant_uid FROM user_accounts m WHERE m.user_id=u.id AND m.account_id="
            + target_account_sql + ") END")


def valid_membership_generation(value) -> bool:
    return value == "workspace_admin" or valid_ledger_uid(value)


_DEVICE_PRINCIPAL = (
    "SELECT u.id,u.role,u.must_change_password,d.id,"
    + _membership_generation_sql("d.scoped_account_id")
    + ",d.mode,d.parent_session_uid,d.scoped_account_id,d.ledger_uid,d.lifecycle_revision "
    "FROM mcp_device_grants d JOIN users u ON u.id=d.user_id "
    "JOIN user_tokens t ON t.session_uid=d.parent_session_uid AND t.user_id=u.id AND t.restore_epoch=d.restore_epoch "
    "JOIN accounts a ON a.id=d.scoped_account_id AND a.ledger_uid=d.ledger_uid "
    "AND a.lifecycle_revision=d.lifecycle_revision "
    "WHERE d.workspace_id=? AND d.restore_epoch=? AND d.approved_at IS NOT NULL AND d.revoked_at IS NULL "
    "AND t.refresh_expires_at>? AND u.is_active=1 AND u.must_change_password=0 "
    "AND a.lifecycle_state='active' AND a.gl_ownership_verified=1 AND d.mode IN ('read','read_write') "
    "AND " + retirement_absence_sql("a") + " "
    "AND d.membership_generation=" + _membership_generation_sql("a.id")
)


def active_mcp_device_principal(query_one, *, workspace_id, restore_epoch, now, pairing_id=None,
                                access_fingerprint=None):
    """签发、实际读写和原待批准回读共享同一授权事实条件。"""
    if (pairing_id is None) == (access_fingerprint is None):
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if pairing_id is not None:
        if not valid_ledger_uid(pairing_id):
            return None
        return query_one(_DEVICE_PRINCIPAL + " AND d.id=?", (workspace_id, restore_epoch, now, pairing_id))
    return query_one(_DEVICE_PRINCIPAL + " AND d.access_hash=? AND d.access_expires_at>?",
                     (workspace_id, restore_epoch, now, access_fingerprint, now))


def _checked_authority(authority: LedgerAuthority | None, account_id: int):
    if not isinstance(authority, LedgerAuthority):
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if account_id != authority.account_id:
        raise BusinessError(code=ErrorCode.ACCOUNT_MISMATCH)
    current = get_runtime_identity()
    if (current.get("restore_epoch"), current["instance_id"], current["workspace_id"]) != (
            authority.restore_epoch, authority.instance_id, authority.workspace_id):
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    return authority


def authorize_ledger_on_connection(query_one, *, account_id: int,
                                   authority: LedgerAuthority | None, write: bool,
                                   retirement_result: bool = False) -> AuthorizedLedger:
    """同一真实连接查当前用户、令牌、成员、账套、生命周期及总账归属。"""
    authority = _checked_authority(authority, account_id)
    now = datetime.now().isoformat(sep=" ")
    if authority.session_kind == "mcp_device":
        user = active_mcp_device_principal(query_one, workspace_id=authority.workspace_id,
            restore_epoch=authority.restore_epoch, now=now, access_fingerprint=authority.access_fingerprint)
        if user is not None and (user[7], user[8], user[9]) != (
                account_id, authority.ledger_uid, authority.lifecycle_revision):
            raise BusinessError(code=ErrorCode.ACCOUNT_ACCESS_DENIED)
        if user is not None and write and user[5] != "read_write":
            raise BusinessError(code=ErrorCode.ACCOUNT_ACCESS_DENIED, data={"reason_code":"mcp_read_only"})
    elif authority.session_kind == "browser":
        user = query_one(
            "SELECT u.id,u.role,u.must_change_password,t.session_uid," + _membership_generation_sql("?") +
            ",COALESCE((SELECT m.must_prove_grant FROM user_accounts m WHERE m.user_id=u.id AND m.account_id=?),0) "
            "FROM user_tokens t JOIN users u ON u.id=t.user_id "
            "WHERE t.access_token_hash=? AND t.access_expires_at>? AND t.restore_epoch=? AND u.is_active=1",
            (account_id, account_id, authority.access_fingerprint, now, authority.restore_epoch),
        )
    else:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if user is None or not valid_ledger_uid(user[3]):
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    if authority.admin_only and user[1] != "admin":
        raise BusinessError(code=ErrorCode.ADMIN_REQUIRED)
    if not valid_membership_generation(user[4]):
        raise BusinessError(code=ErrorCode.ACCOUNT_ACCESS_DENIED)
    header_required = authority.session_kind == "browser" and user[1] != "admin" and bool(user[5])
    if ((authority.membership_generation is not None and authority.membership_generation != user[4])
            or (authority.check_client_grant and header_required and authority.membership_generation is None)):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH,
                            data={"reason_code":"membership_changed"})
    if write and user[2]:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    if write and authority.read_only:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "只读账套授权不能用于修改记录"})
    if retirement_result and (not authority.retirement_control or not authority.lifecycle_control
                              or not authority.admin_only or authority.session_kind != "browser" or not write):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    retired_condition = retirement_absence_sql("a")
    condition = ("NOT " if retirement_result else "") + retired_condition
    book = query_one(
        "SELECT a.ledger_uid,a.lifecycle_state,a.gl_ownership_verified,l.id,a.lifecycle_revision "
        "FROM accounts a LEFT JOIN ledgers l ON l.account_uid=a.ledger_uid WHERE a.id=? AND " + condition,
        (account_id,),
    )
    if book is None or book[0] != authority.ledger_uid:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    is_lifecycle_admin = authority.lifecycle_control and authority.admin_only and user[1] == "admin"
    if write and book[1] != "active" and not is_lifecycle_admin:
        raise BusinessError(code=ErrorCode.LEDGER_READ_ONLY)
    if write and is_lifecycle_admin and authority.lifecycle_revision != book[4]:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    if not is_lifecycle_admin and (
            authority.lifecycle_revision not in (None, book[4])
            or (write and book[4] > 1 and authority.lifecycle_revision is None)):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    if not book[2] and not is_lifecycle_admin:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    return AuthorizedLedger(account_id, book[0], authority.workspace_id, authority.instance_id,
                            authority.restore_epoch, user[0], user[3], book[3], book[4],
                            authority.session_kind, user[6] if authority.session_kind == "mcp_device" else None,
                            user[4], header_required)


def require_authorized_ledger(db, *, account_id: int, authority: LedgerAuthority | None = None,
                              write: bool = False, check_write_intent: bool = False) -> AuthorizedLedger:
    """入口可提前核对写意图而不取锁；实际执行必须在同一UoW写锁内重取授权。"""
    if write:
        from uow import begin_immediate
        begin_immediate(db)
    connection = db.connection()
    verified = authority if authority is not None else current_ledger_authority()
    return authorize_ledger_on_connection(
        lambda sql, params: connection.exec_driver_sql(sql, params).fetchone(),
        account_id=account_id, authority=verified, write=write or check_write_intent,
    )


def require_account_admin(db, *, account_id: int, write: bool = False,
                          check_write_intent: bool = False) -> AuthorizedLedger:
    """目标账的真实管理员校验；不从路由标签、工具名称或显示名推断。"""
    raw = _checked_authority(current_ledger_authority(), account_id)
    return require_authorized_ledger(db, account_id=account_id, authority=replace(raw, admin_only=True),
                                     write=write, check_write_intent=check_write_intent)


def require_account_lifecycle_result(db, *, account_id: int, revision: int) -> AuthorizedLedger:
    """仅限当前生命周期控制入口的原管理员，在已持写锁内核对单步变更结果。"""
    raw = _checked_authority(current_ledger_authority(), account_id)
    connection = db.connection()
    if (not raw.lifecycle_control or not raw.admin_only or raw.session_kind != "browser"
            or type(raw.lifecycle_revision) is not int or type(revision) is not int
            or revision not in (raw.lifecycle_revision, raw.lifecycle_revision + 1)
            or not connection.connection.dbapi_connection.in_transaction):
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return require_authorized_ledger(db, account_id=account_id, write=True,
                                     authority=replace(raw, lifecycle_revision=revision))


def require_account_retirement_result(db, *, account_id: int) -> AuthorizedLedger:
    """只能在确切注销事务中核对原管理员；不能把已注销账当作业务权限返回给路由。"""
    raw = _checked_authority(current_ledger_authority(), account_id)
    connection = db.connection()
    if not connection.connection.dbapi_connection.in_transaction:
        raise BusinessError(code=ErrorCode.LEDGER_IDENTITY_MISMATCH)
    return authorize_ledger_on_connection(
        lambda sql, params: connection.exec_driver_sql(sql, params).fetchone(),
        account_id=account_id, authority=raw, write=True, retirement_result=True,
    )


def require_gl_ledger_owner(db, scope: AuthorizedLedger, gl_ledger_id: int) -> None:
    current = require_authorized_ledger(db, account_id=scope.account_id)
    # 首次正常过账可以在同一事务内初始化已经明确归属的总账，
    # 但用户/会话/工作区/账套必须与审批及回读的上下文一致。
    fields = ("account_id", "ledger_uid", "workspace_id", "instance_id", "restore_epoch",
              "authenticated_user_id", "session_uid", "lifecycle_revision", "session_kind", "parent_session_uid",
              "membership_generation")
    if (any(getattr(current, field) != getattr(scope, field) for field in fields)
            or type(gl_ledger_id) is not int or current.gl_ledger_id != gl_ledger_id
            or scope.gl_ledger_id not in (None, gl_ledger_id)):
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)


def normalize_ledger_scope(authorized) -> LedgerScope:
    return LedgerScope(
        account_id=authorized.account_id,
        ledger_uid=str(authorized.ledger_uid) if authorized.ledger_uid is not None else "",
        workspace_id=str(authorized.workspace_id) if authorized.workspace_id is not None else "",
        instance_id=str(authorized.instance_id) if authorized.instance_id is not None else "",
        restore_epoch=str(authorized.restore_epoch) if authorized.restore_epoch is not None else "",
        authenticated_user_id=str(authorized.authenticated_user_id) if authorized.authenticated_user_id is not None else "",
        session_uid=str(authorized.session_uid) if authorized.session_uid is not None else "",
        gl_ledger_id=authorized.gl_ledger_id,
        lifecycle_revision=authorized.lifecycle_revision,
        session_kind=authorized.session_kind,
        membership_generation=authorized.membership_generation,
        parent_session_uid=authorized.parent_session_uid,
    )



def actual_auth_scope(db, account_id, *, write=True) -> LedgerScope:
    """Only consume the T1 server-authenticated scope, never caller identity."""
    return normalize_ledger_scope(require_authorized_ledger(db, account_id=account_id, authority=None, write=write))


def actual_workspace_scope(db, *, write=True):
    a = require_authorized_workspace(db, write=write, admin_only=True)
    return WorkspaceScope(a.workspace_id, a.instance_id, a.restore_epoch,
                          str(a.authenticated_user_id), a.session_uid, a.role)
