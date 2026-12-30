"""真实已登录桌面管理本机外部助手的明确账户授权。"""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger, require_authorized_workspace
from services import mcp_access
from uow import unit_of_work


router = APIRouter()


class PairingRequest(BaseModel):
    client_name: str = Field(min_length=1, max_length=80)
    access: Literal["read", "read_write"] = "read"


class PairingApproval(BaseModel):
    code: str = Field(pattern=r"^[0-9]{8}$")


@router.get("")
def grants(db: Session = Depends(get_db), account_id: int = Depends(get_account_id)):
    scope = require_authorized_ledger(db, account_id=account_id)
    return {"items": mcp_access.owner_grants(db, scope)}


@router.post("")
def create_pairing(payload: PairingRequest, db: Session = Depends(get_db),
                   account_id: int = Depends(get_account_id)):
    result = None
    try:
        with unit_of_work(db):
            scope = require_authorized_ledger(db, account_id=account_id, write=True)
            name = payload.client_name.strip()
            if not name or any(ord(char) < 32 for char in name):
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "请填写明确的外部助手名称。"})
            result = mcp_access.begin_pairing(db, scope, client_name=name, mode=payload.access)
        return result
    except Exception:
        if result:
            mcp_access.remove_local_secret(scope.workspace_id, result["pairing_id"])
        raise


@router.post("/{pairing_id}/approve")
def approve_pairing(pairing_id: str, payload: PairingApproval, db: Session = Depends(get_db),
                    account_id: int = Depends(get_account_id)):
    with unit_of_work(db):
        scope = require_authorized_ledger(db, account_id=account_id, write=True)
        result = mcp_access.approve_pairing(db, scope, pairing_id, payload.code)
    if result is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "配对码错误、已使用或过期，请核对后重新配对。"})
    return result


@router.delete("/{pairing_id}")
def revoke(pairing_id: str, db: Session = Depends(get_db)):
    with unit_of_work(db):
        scope = require_authorized_workspace(db, write=True, admin_only=False, check_password=True)
        result = mcp_access.revoke_pairing(db, scope, pairing_id)
    return {**result, "local_secret_removed": mcp_access.remove_local_secret(scope.workspace_id, pairing_id)}
