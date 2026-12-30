"""真实账套和恢复批次内的命令确认；旧 HTTP 卡不重放。"""
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import get_db
from commands.confirmation import TOKEN_TTL, pending_command_store, scoped_card_is_live
from errors import BusinessError, ErrorCode
from ledger_authority import current_ledger_authority, require_authorized_ledger
from uow import unit_of_work


router = APIRouter()


def _not_found():
    return BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "确认令牌", "order_id": 0})


def _scope(db, *, write=False):
    binding = current_ledger_authority()
    if binding is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    return require_authorized_ledger(db, account_id=binding.account_id, write=write)


@router.get("/pending")
def list_pending(db: Session = Depends(get_db)):
    scope = _scope(db)
    pending = pending_command_store.list_pending(connection=db.connection(), scope=scope)
    for row in pending:
        row.pop("ledger_uid", None)
    return {"pending": pending}


@router.get("/{token}/status")
def get_status(token: str, db: Session = Depends(get_db)):
    scope = _scope(db)
    record = pending_command_store.get(token, connection=db.connection())
    if not scoped_card_is_live(db.connection(), record, scope):
        return {"status": "not_found", "detail": "确认令牌不存在或已过期"}
    return {
        "status": "approved" if record.approved else "pending",
        "kind": "command", "confirm_token": token, "command_name": record.command_name,
        "summary": record.summary, "created_at": record.created_at,
        "expires_at": record.created_at + TOKEN_TTL,
    }


@router.delete("/{token}")
def cancel_confirm(token: str, db: Session = Depends(get_db)):
    with unit_of_work(db):
        scope = _scope(db, write=True)
        record = pending_command_store.get(token, connection=db.connection())
        if not scoped_card_is_live(db.connection(), record, scope):
            raise _not_found()
        result = db.execute(text(
            "DELETE FROM pending_command_confirms WHERE account_id = :aid AND token = :token"
        ), {"aid": scope.account_id, "token": token})
        if result.rowcount != 1:
            raise _not_found()
    return {"message": f"已取消: {record.summary}", "status": "cancelled"}


@router.post("/{token}")
def confirm_execute(token: str, db: Session = Depends(get_db)):
    """只标记批准；不在此执行命令，更不重放旧格式的HTTP请求。"""
    with unit_of_work(db):
        scope = _scope(db, write=True)
        record = pending_command_store.get(token, connection=db.connection())
        if not scoped_card_is_live(db.connection(), record, scope):
            raise _not_found()
        if not record.approved and not pending_command_store.approve_verified(db, token, scope):
            raise _not_found()
    return {
        "status": "approved", "kind": "command", "confirm_token": token,
        "command_name": record.command_name, "summary": record.summary,
        "detail": "已允许执行。发起方带确认令牌重试后才会真正落地。",
    }
