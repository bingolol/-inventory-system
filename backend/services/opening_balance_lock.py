"""期初余额写入门禁判据。

期初是全部期间的基准，改/再建期初要分两档独立判断：

档1 遮蔽：账套已有未冲红的期初，新期初日期不早于它 → 报表期初改按新期初重算，
而更早那套期初下的挂账口径跟着换掉。这一档与有没有业务凭证无关——只建过期初
还没录业务的账套，连着新建期初同样会静默换基。
档2 补建：没有原期初，但账套已有已过账业务凭证 → 期初晚于业务，报表会把
业务期内的变动重复计进期初。

业务凭证判据取「账套是否存在已过账 AccountMove」，不按单据类型枚举——任何走
总账的业务（发票入账、收付款、银行流水、费用、资产、项目归集…）都会留下凭证。
期初凭证自身（含它的冲红）不算业务凭证，否则档2 会把档1 的活儿重复干一遍、
还把「已过期初 + 新期初」的正常更正通道堵死。
"""
from dataclasses import dataclass
from datetime import date
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from models import OpeningBalance
from models_finance import AccountMove
from operation_result import EntityType


@dataclass(frozen=True)
class ConfirmationNeeded:
    """需要用户显式确认才允许新建期初时的问题描述。"""
    code: ErrorCode
    data: dict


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


def shadowable_opening_balance(db: Session, account_id: int, new_date: date) -> Optional[OpeningBalance]:
    """新期初会遮蔽掉的、日期不晚于它最近一条未冲红期初。"""
    return db.query(OpeningBalance).filter(
        OpeningBalance.account_id == account_id,
        OpeningBalance.is_reversed == False,
        OpeningBalance.date_l1 <= new_date,
    ).order_by(OpeningBalance.date_l1.desc()).first()


def opening_balance_shadow_problem(db: Session, account_id: int, new_date: date) -> Optional[ConfirmationNeeded]:
    """新建期初是否需要显式确认；需要则带出错误码与文案数据。"""
    shadowed = shadowable_opening_balance(db, account_id, new_date)
    if shadowed is not None:
        return ConfirmationNeeded(
            code=ErrorCode.OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED,
            data={
                "date": new_date.isoformat(),
                "previous_date": shadowed.date_l1.isoformat(),
                "previous_id": shadowed.id,
                "require_confirm": True,
            },
        )
    count = posted_business_move_count(db, account_id)
    if count:
        return ConfirmationNeeded(
            code=ErrorCode.OPENING_BALANCE_LATE_CONFIRM_REQUIRED,
            data={
                "date": new_date.isoformat(),
                "move_count": count,
                "require_confirm": True,
            },
        )
    return None


def assert_no_posted_business(db: Session, account_id: int, action: str,
                              details: Optional[str] = None) -> None:
    """已有业务凭证时拒绝修改/删除期初；无业务凭证时放行。"""
    count = posted_business_move_count(db, account_id)
    if count:
        raise BusinessError(
            code=ErrorCode.OPENING_BALANCE_HAS_POSTED_MOVES,
            data={"move_count": count, "action": action, "details": details or ""},
        )
