"""只读解析总账归属。身份缺失或不一致时拒绝，不创建、认领或修改账簿。"""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from ledger_identity import get_normal_account as get_account
from errors import BusinessError, ErrorCode
from models import Account
from models_finance import Ledger


def _bound_general_ledger(db: Session, account: Account):
    """正式总账只按永久身份查。旧代码只能拦下未核对的历史，不提供归属证明。"""
    if not account.gl_ownership_verified:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    ledger = db.query(Ledger).filter(Ledger.account_uid == account.ledger_uid).one_or_none()
    if ledger is None and db.query(Ledger.id).filter(Ledger.code == account.code).first() is not None:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    return ledger


def get_existing_ledger(db: Session, account_id: int) -> Ledger | None:
    """各读路径使用的对象形式，不落库、不按别名认领旧总账。"""
    account = get_account(db, account_id)
    return _bound_general_ledger(db, account) if account is not None else None


def get_existing_ledger_id(db: Session, account_id: int) -> Optional[int]:
    """只读获取 ledger_id；账簿尚未初始化时返回 None。

    GET 接口不能落库：调用 get_or_create_ledger_id 会在读取时建账，
    被 SecureSession 写入守卫拦成 403。
    """
    account = get_account(db, account_id)
    if not account:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"账本不存在: account_id={account_id}"},
        )
    ledger = _bound_general_ledger(db, account)
    return ledger.id if ledger is not None else None


def require_complete_ledger_id(db: Session, account_id: int) -> int:
    """Require the real, complete existing GL. This read never initializes a ledger."""
    from account_codes import CHART_OF_ACCOUNTS
    from models_finance import LedgerAccount

    account = get_account(db, account_id)
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND, data={"account_id": account_id})
    ledger = _bound_general_ledger(db, account)
    existing = {row.code for row in db.query(LedgerAccount.code).filter_by(ledger_id=ledger.id)} if ledger else set()
    required = {code for code, _, _ in CHART_OF_ACCOUNTS}
    if ledger is None or not required <= existing:
        raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED,
                            data={"account_name": account.name, "account_id": account.id,
                                  "details": "原总账或标准科目缺失；必须通过明确合法初始化/离线修复，不在业务或查询中自动创建"})
    return ledger.id
