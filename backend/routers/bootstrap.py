import hashlib
import secrets
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from database import get_db
from services import auth_audit
from models import User, UserAccount
from commands.account_commands import bootstrap_first_account

from schemas.user import BootstrapInitRequest
router = APIRouter()


@router.post("/init")
def bootstrap_init(body: BootstrapInitRequest, request: Request,
                   db: Session = Depends(get_db)):
    """首次建账入口：纳税人类型与城建税档次必须显式选择（缺值 422、值不合法报错带合法值清单）。

    admin 初始口令随机生成，仅在本次响应里返回一次，服务端只存哈希——
    不再存在任何写死的口令。
    """
    account = bootstrap_first_account(db, body.taxpayer_type, body.urban_tax_rate_tier)

    salt = secrets.token_hex(16)
    initial_password = secrets.token_urlsafe(12)
    password_hash = hashlib.pbkdf2_hmac('sha256', initial_password.encode(), salt.encode(), 100000).hex()
    admin = User(
        username="admin",
        password_hash=password_hash,
        password_salt=salt,
        account_id=account.id,
        role="admin",
        is_active=True,
        failed_login_count=0,
        must_change_password=False,
    )
    db.add(admin)
    db.flush()
    db.add(UserAccount(user_id=admin.id, account_id=account.id,
                       granted_by="system:bootstrap"))
    auth_audit.record(db, auth_audit.BOOTSTRAP_INIT, success=True, actor=admin,
                      request=request, account_id=account.id,
                      detail={"username": admin.username, "account_id": account.id})

    db.commit()
    return {"status": "ok", "account_id": account.id,
            "username": "admin", "initial_password": initial_password}
