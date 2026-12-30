"""MCP 账本会话：显式选中工作区内不可变的账本代际，不默认用第一本账。"""

import os
import threading

import database
import models
from errors import BusinessError, ErrorCode
from instance_identity import get_runtime_identity
from ledger_identity import require_ledger_uid, valid_ledger_uid


_lock = threading.Lock()
_current_account_id = 0
_current_ledger_uid: str | None = None
_process_identity = get_runtime_identity()


def init_default_account() -> int:
    """显式绑定要同时提供实例、数字账本号与账本代际。"""
    global _current_account_id, _current_ledger_uid

    with _lock:
        _current_account_id = 0
        _current_ledger_uid = None
    env_id = os.environ.get("MCP_ACCOUNT_ID")
    if env_id:
        set_current_account_id(int(env_id), os.environ.get("MCP_INSTANCE_ID"), os.environ.get("MCP_LEDGER_UID"))
    return get_current_account_id()


def _selected() -> tuple[int, str] | None:
    with _lock:
        if _current_account_id and _current_ledger_uid is not None:
            return _current_account_id, _current_ledger_uid
        return None


def get_current_account_id() -> int:
    with _lock:
        return _current_account_id


def _require_instance() -> None:
    if get_runtime_identity() != _process_identity:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)


def get_connection_context() -> dict:
    """发现实例和可选账本；只在当前代际仍匹配时回显选择。"""
    _require_instance()
    with database.SessionLocal() as db:
        accounts = list_all_accounts(db)
    selected = _selected()
    return {"identity": dict(_process_identity), "accounts": accounts,
            "current_account": next((item for item in accounts if (item["id"], item["ledger_uid"]) == selected), None)}


def set_current_account_id(account_id: int, instance_id: str, ledger_uid: str) -> None:
    """核对实例、账本和代际后切换；失败不改变原选择。"""
    global _current_account_id, _current_ledger_uid
    _require_instance()
    if instance_id != _process_identity["instance_id"]:
        raise BusinessError(code=ErrorCode.INSTANCE_MISMATCH)
    if type(account_id) is not int:
        raise BusinessError(code=ErrorCode.ACCOUNT_SELECTION_REQUIRED)
    with database.SessionLocal() as db:
        if db.get(models.Account, account_id) is None:
            raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                                data={"account_id": account_id, "available_accounts": list_all_accounts(db)})
        require_ledger_uid(db, account_id, ledger_uid)
    with _lock:
        _current_account_id, _current_ledger_uid = account_id, ledger_uid


def require_selected_account(db, account_id: int | None = None) -> tuple[int, str]:
    _require_instance()
    selected = _selected()
    if selected is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_SELECTION_REQUIRED)
    aid, uid = selected
    if account_id is not None and account_id != aid:
        raise BusinessError(code=ErrorCode.ACCOUNT_MISMATCH)
    require_ledger_uid(db, aid, uid)
    return selected


def require_account_id() -> int:
    with database.SessionLocal() as db:
        return require_selected_account(db)[0]


def list_all_accounts(db) -> list:
    """只回传可核实代际的账本；旧编号或显示名称不能用于选择。"""
    accounts = db.query(models.Account).order_by(models.Account.id.asc()).all()
    return [
        {
            "id": a.id,
            "ledger_uid": a.ledger_uid,
            "name": a.name,
            "code": a.code,
            "type": a.type,
            "taxpayer_type": a.taxpayer_type_l3,
        }
        for a in accounts if valid_ledger_uid(a.ledger_uid)
    ]
