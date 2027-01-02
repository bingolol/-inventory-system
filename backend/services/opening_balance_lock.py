"""期初余额写入门禁判据。

期初是全部期间的基准，新建期初分两类独立判断：
- 已有未冲红期初：走「冲红旧期初 + 按新数字重建」通道，旧期初已影响后续业务时
  拒绝自动替换（影响范围判定与重建核对见 opening_balance_rebuild.py）；
- 没有原期初但账套已有已过账业务凭证：期初晚于业务，报表会把业务期内的变动
  重复计进期初，需要显式确认。

业务凭证判据取「账套是否存在已过账 AccountMove」，不按单据类型枚举——任何走
总账的业务（发票入账、收付款、银行流水、费用、资产、项目归集…）都会留下凭证。
期初凭证自身（含它的冲红）不算业务凭证。
"""
from sqlalchemy import or_
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType


def posted_business_move_count(db: Session, account_id: int) -> int:
    """账套里已过账的业务凭证张数（不含期初凭证本身）。"""
    from services.general_ledger_identity import get_existing_ledger_id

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
                              details: str = None) -> None:
    """已有业务凭证时拒绝修改/删除期初；无业务凭证时放行。"""
    count = posted_business_move_count(db, account_id)
    if count:
        raise BusinessError(
            code=ErrorCode.OPENING_BALANCE_HAS_POSTED_MOVES,
            data={"move_count": count, "action": action, "details": details or ""},
        )
