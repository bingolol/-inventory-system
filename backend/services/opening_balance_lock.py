"""期初余额写入门禁判据。

期初是全部期间的基准，业务凭证按当时的期初挂账；再动期初会让新旧两套口径叠加。
判据取「账套是否存在已过账的业务凭证」，不按单据类型枚举——任何走总账的业务
（发票入账、收付款、银行流水、费用、资产、项目归集…）都会留下 AccountMove，
在这里一律覆盖。期初凭证自身（含它的冲红）不算业务凭证，否则建账套流程被误伤。
"""
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType


def posted_business_move_count(db: Session, account_id: int) -> int:
    """账套里已过账的业务凭证张数（不含期初凭证本身）。"""
    from finance_integration import get_existing_ledger_id

    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return 0
    return db.query(AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.state == "posted",
        or_(
            AccountMove.source_type.is_(None),
            AccountMove.source_type != EntityType.OPENING_BALANCE.value,
        ),
    ).count()


def assert_no_posted_business(db: Session, account_id: int, action: str,
                              details: Optional[str] = None) -> None:
    """已有业务凭证时拒绝修改/删除期初；无业务凭证时放行。"""
    count = posted_business_move_count(db, account_id)
    if count:
        raise BusinessError(
            code=ErrorCode.OPENING_BALANCE_HAS_POSTED_MOVES,
            data={"move_count": count, "action": action, "details": details or ""},
        )
