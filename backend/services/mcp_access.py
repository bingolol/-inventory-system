"""待授权设备与独立短会话：不返回或记录设备秘密、短令牌与浏览器凭据。"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
import secrets
from uuid import uuid4

from errors import BusinessError, ErrorCode
from instance_identity import get_runtime_identity
from ledger_authority import active_mcp_device_principal
from ledger_identity import valid_ledger_uid
from models import McpDeviceGrant
from uow import begin_immediate, unit_of_work


CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(minutes=15)
MAX_ATTEMPTS = 5
MAX_PENDING = 3


def _hash(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _code_hash(pairing_id, code):
    return _hash(f"{pairing_id}:{code}")


def _denied():
    return BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID, data={"reason_code":"mcp_grant_invalid"})


def _public(row):
    now = datetime.now()
    state = ("revoked" if row.revoked_at else "approved" if row.approved_at else
             "expired" if row.code_expires_at <= now or row.attempts >= MAX_ATTEMPTS else "pending")
    return {"pairing_id": row.id, "account_id": row.scoped_account_id, "ledger_uid": row.ledger_uid,
            "client_name": row.client_name, "access": row.mode, "status": state}


def _vault():
    try:
        from mcp_credential_store import (McpCredentialStoreError, delete_device_secret,
                                          load_device_secret, save_device_secret)
    except ImportError:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED, data={"reason_code":"mcp_secure_storage_unavailable"}) from None
    return McpCredentialStoreError, save_device_secret, load_device_secret, delete_device_secret


def begin_pairing(db, scope, *, client_name, mode):
    now = datetime.now()
    pending = db.query(McpDeviceGrant).filter_by(user_id=scope.authenticated_user_id, workspace_id=scope.workspace_id,
                                      restore_epoch=scope.restore_epoch, approved_at=None, revoked_at=None).filter(
        McpDeviceGrant.code_expires_at > now, McpDeviceGrant.attempts < MAX_ATTEMPTS).count()
    if pending >= MAX_PENDING:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "待确认授权已达上限，请先处理或等待过期。"})
    error, save, _, _ = _vault()
    pairing_id = uuid4().hex
    code = f"{secrets.randbelow(100_000_000):08d}"
    device_secret = secrets.token_urlsafe(32)
    try:
        save(scope.workspace_id, pairing_id, device_secret)
    except error:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED, data={"reason_code":"mcp_secure_storage_failed"}) from None
    row = McpDeviceGrant(id=pairing_id, user_id=scope.authenticated_user_id, parent_session_uid=scope.session_uid,
        workspace_id=scope.workspace_id, restore_epoch=scope.restore_epoch, scoped_account_id=scope.account_id,
        ledger_uid=scope.ledger_uid, lifecycle_revision=scope.lifecycle_revision, client_name=client_name,
        mode=mode, membership_generation=scope.membership_generation,
        device_hash=_hash(device_secret), code_hash=_code_hash(pairing_id, code), attempts=0,
        code_expires_at=now + CODE_TTL, created_at=now)
    db.add(row)
    return {**_public(row), "code": code, "expires_at": row.code_expires_at}


def remove_local_secret(workspace_id, pairing_id):
    """数据库撤回先成立；文件清理失败也不能重新启用已经撤回的授予。"""
    try:
        error, _, _, remove = _vault()
    except BusinessError:
        return False
    try:
        remove(workspace_id, pairing_id)
    except error:
        return False
    return True


def owner_grants(db, scope):
    rows = db.query(McpDeviceGrant).filter_by(user_id=scope.authenticated_user_id, workspace_id=scope.workspace_id,
        restore_epoch=scope.restore_epoch, scoped_account_id=scope.account_id, ledger_uid=scope.ledger_uid).order_by(
        McpDeviceGrant.created_at.desc()).all()
    connection = db.connection()
    def query(sql, args):
        return connection.exec_driver_sql(sql, args).fetchone()

    grants = []
    for row in rows:
        public = _public(row)
        if public["status"] == "approved" and active_mcp_device_principal(query,
                workspace_id=scope.workspace_id, restore_epoch=scope.restore_epoch,
                now=datetime.now().isoformat(sep=" "), pairing_id=row.id) is None:
            public["status"] = "expired"
        if public["status"] == "approved":
            public["launch_config"] = None  # 路径交付尚待独立的本人授权与安全验收。
        grants.append(public)
    return grants


def approve_pairing(db, scope, pairing_id, code):
    """返回None代表实际否决，调用者须先提交计次再返回错误。"""
    row = db.get(McpDeviceGrant, pairing_id) if valid_ledger_uid(pairing_id) else None
    if (row is None or row.approved_at is not None or row.revoked_at is not None or row.code_hash is None
            or row.code_expires_at <= datetime.now() or row.attempts >= MAX_ATTEMPTS
            or (row.user_id, row.parent_session_uid, row.restore_epoch, row.workspace_id,
                row.scoped_account_id, row.ledger_uid, row.lifecycle_revision, row.membership_generation) != (
                    scope.authenticated_user_id, scope.session_uid, scope.restore_epoch, scope.workspace_id,
                    scope.account_id, scope.ledger_uid, scope.lifecycle_revision, scope.membership_generation)):
        return None
    if not secrets.compare_digest(row.code_hash, _code_hash(pairing_id, code)):
        row.attempts += 1
        if row.attempts >= MAX_ATTEMPTS:
            row.code_hash = None
        return None
    row.code_hash = None
    row.approved_at = datetime.now()
    return {**_public(row), "launch_config": None}


def revoke_pairing(db, scope, pairing_id):
    row = db.get(McpDeviceGrant, pairing_id) if valid_ledger_uid(pairing_id) else None
    if row is None or (row.user_id, row.workspace_id) != (scope.authenticated_user_id, scope.workspace_id):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "外部助手授权", "order_id": 0})
    if row.revoked_at is None:
        row.revoked_at = datetime.now()
        row.code_hash = None
        row.access_hash = None
        row.access_expires_at = None
    return _public(row)


@dataclass(frozen=True)
class DeviceAccess:
    secret: str = field(repr=False)
    expires_at: datetime
    account_id: int
    ledger_uid: str
    lifecycle_revision: int


def exchange_local_device_access(db, pairing_id):
    """仅受信本地MCP启动器调用。不对HTTP/MCP工具暴露签发/设备秘密。"""
    from database import _request_write_perm

    if not valid_ledger_uid(pairing_id):
        raise _denied()
    identity = get_runtime_identity()
    error, _, load, _ = _vault()
    try:
        device_secret = load(identity["workspace_id"], pairing_id)
    except error:
        raise _denied() from None
    if not isinstance(device_secret, str) or not device_secret:
        raise _denied()
    mark = _request_write_perm.set(True)
    try:
        with unit_of_work(db):
            begin_immediate(db)
            row = db.get(McpDeviceGrant, pairing_id)
            if row is None or not secrets.compare_digest(row.device_hash, _hash(device_secret)):
                raise _denied()
            now = datetime.now()
            conn = db.connection()
            live = active_mcp_device_principal(lambda sql, args: conn.exec_driver_sql(sql, args).fetchone(),
                workspace_id=identity["workspace_id"], restore_epoch=identity.get("restore_epoch"),
                now=now.isoformat(sep=" "), pairing_id=pairing_id)
            if live is None:
                raise _denied()
            secret = secrets.token_urlsafe(32)
            row.access_hash = _hash(secret)
            row.access_expires_at = now + ACCESS_TTL
            result = DeviceAccess(secret, row.access_expires_at,
                                  row.scoped_account_id, row.ledger_uid, row.lifecycle_revision)
        return result
    finally:
        _request_write_perm.reset(mark)
