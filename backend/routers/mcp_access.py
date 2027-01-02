"""真实已登录桌面管理本机外部助手的明确账户授权。"""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger, require_authorized_workspace
from services import mcp_access
from schemas.action_receipts import PairingCreatedOut, PairingApprovedOut, PairingGrantListOut
from uow import unit_of_work


router = APIRouter()


class PairingRequest(BaseModel):
    client_name: str = Field(min_length=1, max_length=80)
    access: Literal["read", "read_write"] = "read"


class PairingApproval(BaseModel):
    code: str = Field(pattern=r"^[0-9]{8}$")


class PairingRevocationOut(BaseModel):
    """Revoked public device identity plus the actual independent local cleanup result."""
    model_config = ConfigDict(extra="forbid", strict=True)

    pairing_id: str
    account_id: int
    ledger_uid: str
    client_name: str
    access: str
    status: Literal["revoked"]
    local_secret_removed: bool


@router.get("", response_model=PairingGrantListOut)
def grants(db: Session = Depends(get_db), account_id: int = Depends(get_account_id)):
    scope = require_authorized_ledger(db, account_id=account_id)
    public = {"items": mcp_access.owner_grants(db, scope)}
    try:
        return PairingGrantListOut.model_validate(public)
    except ValidationError:
        # A malformed public projection must not reach FastAPI's generic
        # validation/error logging: raw inputs may contain device secrets.
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": "外部助手授权清单未通过公开字段校验，请联系管理员核对。",
            "reason_code": "mcp_public_grants_invalid",
        }) from None


@router.post("", response_model=PairingCreatedOut)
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


@router.post("/{pairing_id}/approve", response_model=PairingApprovedOut)
def approve_pairing(pairing_id: str, payload: PairingApproval, db: Session = Depends(get_db),
                    account_id: int = Depends(get_account_id)):
    with unit_of_work(db):
        scope = require_authorized_ledger(db, account_id=account_id, write=True)
        result = mcp_access.approve_pairing(db, scope, pairing_id, payload.code)
    if result is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "配对码错误、已使用或过期，请核对后重新配对。"})
    return result


@router.delete("/{pairing_id}", response_model=PairingRevocationOut)
def revoke(pairing_id: str, db: Session = Depends(get_db)):
    with unit_of_work(db):
        scope = require_authorized_workspace(db, write=True, admin_only=False, check_password=True)
        result = mcp_access.revoke_pairing(db, scope, pairing_id)
    return {**result, "local_secret_removed": mcp_access.remove_local_secret(scope.workspace_id, pairing_id)}
