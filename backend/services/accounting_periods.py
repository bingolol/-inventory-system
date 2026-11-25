"""会计期间状态查询：月结/关账判断的唯一入口。"""
from datetime import date, datetime
from typing import Tuple

from sqlalchemy.orm import Session

import models
from models_finance import AccountMove, AccountPeriod, Ledger
from operation_result import EntityType


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)
    if len(text) == 7:
        text = f"{text}-01"
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def period_label(value) -> str:
    return _as_date(value).strftime("%Y-%m")


def _month_range(value: date) -> Tuple[date, date]:
    start = value.replace(day=1)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1, day=1)
    else:
        end = start.replace(month=start.month + 1, day=1)
    return start, end


def get_ledger(db: Session, account_id: int):
    account = db.get(models.Account, account_id)
    if not account:
        return None
    return db.query(Ledger).filter(Ledger.code == account.code).first()


def is_period_closed(db: Session, account_id: int, value) -> bool:
    """期间是否已月结：期间表关闭标记或期间内存在未冲红的 period_close 凭证。"""
    if value is None:
        return False
    value = _as_date(value)
    ledger = get_ledger(db, account_id)
    if not ledger:
        return False

    period = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger.id,
        AccountPeriod.date_start <= value,
        AccountPeriod.date_end >= value,
    ).first()
    if period and (
        (period.state or "").lower() in ("closed", "closing")
        or period.cost_closed
        or period.profit_closed
    ):
        return True

    start, end = _month_range(value)
    move = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
        AccountMove.is_reversal == False,
        AccountMove.date_l1 >= start,
        AccountMove.date_l1 < end,
    ).first()
    return move is not None
