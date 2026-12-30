import hashlib
import secrets
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from database import get_db
from errors import BusinessError, ErrorCode
from services import auth_audit
from models import Account, User, UserAccount
from finance_integration import initialize_bootstrap_ledger
from schemas.user import BootstrapInitRequest
from services.taxpayer_history import (INITIAL_IDENTITY_BASELINE_DATE,
                                       record_initial_history,
                                       validate_initial_tax_fields)

router = APIRouter()


@router.post("/init")
def bootstrap_init(body: BootstrapInitRequest, request: Request,
                   db: Session = Depends(get_db)):
    """首次建账入口：纳税人类型与城建税档次必须显式选择（缺值 422、值不合法报错带合法值清单）。

    admin 初始口令随机生成，仅在本次响应里返回一次，服务端只存哈希——
    不再存在任何写死的口令。
    """
    # 只允许在“既无用户也无账本”的空库调用。B2 之后若只判断账本，
    # 已有用户的库仍能从这里再建一个 admin，等于绕过注册的后门。
    from uow import begin_immediate
    begin_immediate(db)
    has_user = db.query(User.id).first() is not None
    has_account = db.query(Account.id).first() is not None
    if has_user or has_account:
        raise BusinessError(code=ErrorCode.BOOTSTRAP_ALREADY_INITIALIZED)

    validate_initial_tax_fields(body.taxpayer_type, body.urban_tax_rate_tier)
    account = Account(name="公司账本", type="company", code="company",
                      taxpayer_type_l3=body.taxpayer_type,
                      urban_tax_rate_tier_l3=body.urban_tax_rate_tier)
    db.add(account)
    db.flush()
    # 身份记录与 AccountCreate 默认同一基线：生效日取建账当天会让早于今天的业务
    # 全部落进 before_baseline，新账本连一张历史发票都录不进去。
    record_initial_history(db, account, account.taxpayer_type_l3,
                           effective_date=INITIAL_IDENTITY_BASELINE_DATE)

    initialize_bootstrap_ledger(db, account.id)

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
