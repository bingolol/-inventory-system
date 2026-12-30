"""MCP 账本会话：显式选中工作区内不可变的账本代际，不默认用第一本账。"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
import os
from pathlib import Path
import threading

import database
import models
from errors import BusinessError, ErrorCode
from instance_identity import get_runtime_identity
from dependencies import get_user_from_token
from ledger_authority import (
    bind_ledger_authority, bind_mcp_ledger_authority, current_ledger_authority,
    ledger_authority_scope, require_authorized_ledger,
)
from ledger_identity import valid_ledger_uid


_lock = threading.Lock()
_device_lock = threading.Lock()
_device_access = None
_device_pairing = None
_current_account_id = 0
_current_ledger_uid: str | None = None
_current_lifecycle_revision: int | None = None
_process_identity = get_runtime_identity()


def init_default_account() -> int:
    """显式绑定要同时提供实例、数字账本号与账本代际。"""
    global _current_account_id, _current_ledger_uid, _current_lifecycle_revision

    with _lock:
        _current_account_id = 0
        _current_ledger_uid = None
        _current_lifecycle_revision = None
    env_id = os.environ.get("MCP_ACCOUNT_ID")
    if env_id:
        set_current_account_id(int(env_id), os.environ.get("MCP_INSTANCE_ID"), os.environ.get("MCP_LEDGER_UID"))
    return get_current_account_id()


def _selected() -> tuple[int, str, int] | None:
    with _lock:
        if _current_account_id and _current_ledger_uid is not None and _current_lifecycle_revision is not None:
            return _current_account_id, _current_ledger_uid, _current_lifecycle_revision
        return None


def get_current_account_id() -> int:
    with _lock:
        return _current_account_id


def _require_instance() -> None:
    if get_runtime_identity() != _process_identity:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)


def _test_credential():
    """仅运行标记经校验且非正式封印的隔离假账可使用合成测试宿主令牌。"""
    from workspace import get_test_run_id, get_workspace_root
    from workspace_seal import restore_identity_epoch

    if get_test_run_id() and restore_identity_epoch(Path(get_workspace_root())) is None:
        return os.environ.get("INVENTORY_MCP_ACCESS_TOKEN", "")
    return ""


def paired_host():
    return bool(os.environ.get("INVENTORY_MCP_PAIRING_ID", ""))


def _paired_access():
    from services.mcp_access import exchange_local_device_access

    global _device_access, _device_pairing
    _require_instance()
    pair = os.environ.get("INVENTORY_MCP_PAIRING_ID", "")
    if not valid_ledger_uid(pair):
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED, message="外部助手尚未完成桌面配对。")
    with _device_lock:
        if (_device_access is None or _device_pairing != pair
                or (current_ledger_authority() is None
                    and _device_access.expires_at <= datetime.now() + timedelta(seconds=30))):
            with database.SessionLocal() as db:
                _device_access = exchange_local_device_access(db, pair)
            _device_pairing = pair
        return _device_access


def _authority(account_id, ledger_uid, revision, *, read_only):
    instance = _process_identity["instance_id"]
    if paired_host():
        credential = _paired_access()
        if (account_id, ledger_uid) != (credential.account_id, credential.ledger_uid):
            raise BusinessError(code=ErrorCode.ACCOUNT_ACCESS_DENIED)
        return bind_mcp_ledger_authority(account_id, ledger_uid, instance, credential.secret,
            read_only=read_only, lifecycle_revision=revision or credential.lifecycle_revision)
    token = _test_credential()
    if not token:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED, message="请先在已登录的桌面软件中授权外部助手。")
    return bind_ledger_authority(account_id, ledger_uid, instance, token,
                                 read_only=read_only, lifecycle_revision=revision)


@contextmanager
def paired_ledger_read_snapshot():
    """可信设备不借用网页的其它账套权限，只发现本机明确授权的这一个账套。"""
    access = _paired_access()
    proof = _authority(access.account_id, access.ledger_uid, access.lifecycle_revision, read_only=True)
    with database.SessionLocal() as db, ledger_authority_scope(proof):
        yield db, require_authorized_ledger(db, account_id=proof.account_id)


@contextmanager
def authenticated_workspace_snapshot():
    """只读本人工作区发现与页面提示：校验真实宿主登录，不需要先选账。"""
    from ledger_authority import bind_workspace_authority, require_authorized_workspace, workspace_authority_scope

    _require_instance()
    proof = bind_workspace_authority(_process_identity["instance_id"], _test_credential())
    with database.SessionLocal() as db, workspace_authority_scope(proof):
        yield db, require_authorized_workspace(db, admin_only=False, check_password=True, read_snapshot=True)


def _discovery_user(db):
    token = _test_credential()
    if not token:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    user = get_user_from_token(token, db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_TOKEN_INVALID)
    return user


def get_connection_context() -> dict:
    """发现实例和可选账本；只在当前代际仍匹配时回显选择。"""
    _require_instance()
    if paired_host():
        with paired_ledger_read_snapshot() as (db, grant):
            accounts = _published_accounts(db.query(models.Account).filter_by(id=grant.account_id).all())
    else:
        with database.SessionLocal() as db:
            accounts = list_all_accounts(db)
    selected = _selected()
    return {"identity": dict(_process_identity), "accounts": accounts,
            "current_account": next((item for item in accounts if (item["id"], item["ledger_uid"], item["lifecycle_revision"]) == selected), None)}


def set_current_account_id(account_id: int, instance_id: str, ledger_uid: str) -> None:
    """核对实例、账本和代际后切换；失败不改变原选择。"""
    global _current_account_id, _current_ledger_uid, _current_lifecycle_revision
    _require_instance()
    if instance_id != _process_identity["instance_id"]:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    if type(account_id) is not int:
        raise BusinessError(code=ErrorCode.ACCOUNT_SELECTION_REQUIRED)
    visible = get_connection_context()["accounts"]
    if not any(book["id"] == account_id for book in visible):
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id, "available_accounts": visible})
    authority = _authority(account_id, ledger_uid, None, read_only=True)
    with database.SessionLocal() as db, ledger_authority_scope(authority):
        verified = require_authorized_ledger(db, account_id=account_id, authority=authority)
    with _lock:
        _current_account_id, _current_ledger_uid = account_id, ledger_uid
        _current_lifecycle_revision = verified.lifecycle_revision


def require_selected_authority(db, account_id: int | None = None, *, read_only=False):
    _require_instance()
    selected = _selected()
    if selected is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_SELECTION_REQUIRED)
    aid, uid, revision = selected
    if account_id is not None and account_id != aid:
        raise BusinessError(code=ErrorCode.ACCOUNT_MISMATCH)
    authority = _authority(aid, uid, revision, read_only=read_only)
    with ledger_authority_scope(authority):
        verified = require_authorized_ledger(db, account_id=aid, authority=authority,
                                             check_write_intent=not read_only)
    return replace(authority, membership_generation=verified.membership_generation)


def require_selected_account(db, account_id: int | None = None) -> tuple[int, str]:
    proof = require_selected_authority(db, account_id, read_only=True)
    return proof.account_id, proof.ledger_uid


def require_account_id() -> int:
    with database.SessionLocal() as db:
        return require_selected_account(db)[0]


def list_all_accounts(db) -> list:
    """只回传可核实代际的账本；旧编号或显示名称不能用于选择。"""
    user = _discovery_user(db)
    from ledger_identity import normal_ledger_filter
    query = db.query(models.Account).filter(normal_ledger_filter())
    if user.role != "admin":
        member_books = db.query(models.UserAccount.account_id).filter(models.UserAccount.user_id == user.id)
        query = query.filter(models.Account.id.in_(member_books))
    return _published_accounts(query.order_by(models.Account.id.asc()).all())


def _published_accounts(accounts):
    return [
        {
            "id": a.id,
            "ledger_uid": a.ledger_uid,
            "lifecycle_state": a.lifecycle_state,
            "lifecycle_revision": a.lifecycle_revision,
            "name": a.name,
            "code": a.code,
            "type": a.type,
            "taxpayer_type": a.taxpayer_type_l3,
        }
        for a in accounts if valid_ledger_uid(a.ledger_uid)
    ]
