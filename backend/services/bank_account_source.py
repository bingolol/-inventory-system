"""Scoped bank-account identity lookup shared by reads and locked writers."""
from models import BankAccount
from errors import BusinessError, ErrorCode


def require_bank_account(db, account_id: int, bank_account_id: int, *, lock: bool = False) -> BankAccount:
    """查找当前账本的银行账户；调用方的事务与锁意图保持不变。"""
    query = db.query(BankAccount).filter(
        BankAccount.id == bank_account_id,
        BankAccount.account_id == account_id,
    )
    if lock:
        query = query.with_for_update()
    account = query.first()
    if account is None:
        raise BusinessError(
            code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
            data={"bank_account_id": bank_account_id},
        )
    return account
