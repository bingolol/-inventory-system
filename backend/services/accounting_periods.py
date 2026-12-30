"""会计期间状态：月结/关账判断与期间状态维护的唯一入口。"""
from datetime import date, datetime
from typing import Iterable, List, Set, Tuple

from sqlalchemy.orm import Session

import models
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountPeriod, Ledger
from operation_result import EntityType
from utils.period import next_month_start, parse_period, period_bounds, period_hash, validate_period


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
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        return None
    return db.query(Ledger).filter(Ledger.code == account.code).first()


def _reversed_move_ids(db: Session, ledger_id: int, move_ids: Iterable[int]) -> Set[int]:
    """已被已过账反向凭证指向的原凭证 id 集合（冲红后原凭证不再生效）。"""
    ids = list(move_ids)
    if not ids:
        return set()
    rows = db.query(AccountMove.reversed_entry_id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.is_reversal == True,
        AccountMove.state == "posted",
        AccountMove.reversed_entry_id.in_(ids),
    ).all()
    return {row[0] for row in rows if row[0] is not None}


def effective_close_moves(
    db: Session,
    ledger_id: int,
    start: date,
    end_exclusive: date,
    source_type: str = EntityType.PERIOD_CLOSE.value,
) -> List[AccountMove]:
    """期间 [start, end_exclusive) 内仍生效（未被反向凭证冲红）的正向结转凭证。"""
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.is_reversal == False,
        AccountMove.date_l1 >= start,
        AccountMove.date_l1 < end_exclusive,
    ).all()
    if not moves:
        return []
    reversed_ids = _reversed_move_ids(db, ledger_id, [move.id for move in moves])
    return [move for move in moves if move.id not in reversed_ids]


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
    return bool(effective_close_moves(db, ledger.id, start, end))


def mark_period_closed(db: Session, ledger_id: int, period: str) -> AccountPeriod:
    """月结完成后写入期间关闭状态。

    没有损益可结转的月份不会生成 period_close 凭证，必须由这条状态表达「已月结」；
    否则预览与写拦截都看不到关闭标记，同月业务仍可写入。
    """
    start, end = period_bounds(period)
    row = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger_id,
        AccountPeriod.name == period,
    ).first()
    if row is None:
        row = AccountPeriod(ledger_id=ledger_id, name=period)
        db.add(row)
    row.date_start = start
    row.date_end = end
    row.state = "closed"
    row.profit_closed = True
    db.flush()
    return row


def reopen_period(db: Session, account_id: int, period: str) -> dict:
    """反月结：冲红本期仍生效的结转/年结凭证，并把期间状态恢复为未月结。

    只给带审计记录的反月结命令调用；冲红凭证与原凭证都保留，重新月结时再按
    当时余额结转。期间未月结时拒绝，避免把普通状态改写伪装成反月结。
    """
    from finance_integration import reverse_journal

    validate_period(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND, data={"account_id": account_id})
    ledger = get_ledger(db, account_id)
    if not ledger:
        raise BusinessError(
            code=ErrorCode.LEDGER_NOT_INITIALIZED,
            data={"account_name": account.name, "account_id": account_id},
        )

    start_date, end_date = period_bounds(period)
    end_exclusive = next_month_start(start_date)
    if not is_period_closed(db, account_id, start_date):
        raise BusinessError(
            code=ErrorCode.PERIOD_NOT_CLOSED,
            data={"details": f"期间 {period} 未月结，无需反月结", "period": period},
        )

    _, close_dt = parse_period(period)
    targets = []
    for source_type in (EntityType.YEAR_CLOSE.value, EntityType.PERIOD_CLOSE.value):
        for move in effective_close_moves(db, ledger.id, start_date, end_exclusive, source_type):
            key = (move.source_type, move.source_id)
            if key not in targets:
                targets.append(key)

    # 仅回滚本修复后生成、且尚未形成 VAT 申报快照的月度减免；旧季结和已申报
    # 凭证保持原状，不借反月结去推定/覆盖历史税务事实。
    from models_finance import VATDeclaration
    monthly_sid = period_hash(period, "monthly_exemption")
    filed = db.query(VATDeclaration.id).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period_start <= end_date,
        VATDeclaration.period_end >= start_date,
    ).first()
    if not filed:
        for move in effective_close_moves(db, ledger.id, start_date, end_exclusive,
                                          EntityType.VAT_EXEMPTION.value):
            if move.source_id == monthly_sid:
                targets.append((move.source_type, move.source_id))

    reversed_vouchers = []
    for source_type, source_id in targets:
        reversal = reverse_journal(
            db, account_id, source_type, source_id,
            reversal_date=close_dt, force=True,
        )
        if reversal is not None:
            reversed_vouchers.append({
                "source_type": source_type,
                "original_id": reversal.reversed_entry_id,
                "reversal_id": reversal.id,
            })

    row = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger.id,
        AccountPeriod.name == period,
    ).first()
    if row is None:
        row = AccountPeriod(ledger_id=ledger.id, name=period)
        db.add(row)
    row.date_start = start_date
    row.date_end = end_date
    row.state = "open"
    row.cost_closed = False
    row.profit_closed = False
    db.flush()

    return {
        "status": "reopened",
        "period": period,
        "closed": False,
        "account_period_id": row.id,
        "reversed_vouchers": reversed_vouchers,
    }
