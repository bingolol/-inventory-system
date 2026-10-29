"""纳税人身份历史：日级解析、变更、更正与区间切分。"""
from datetime import date, datetime, timedelta
from typing import NamedTuple, Optional

from sqlalchemy.orm import Session

import models
from enums import TaxpayerType
from errors import BusinessError, ErrorCode
from utils.period import validate_period

_IDENTITY_TYPES = (TaxpayerType.SMALL_SCALE, TaxpayerType.GENERAL)
_CONFIRMED = "confirmed"
_UNCONFIRMED = "unconfirmed"
_REASON_LABELS = {
    "no_record": "无身份记录",
    "missing_effective_date": "缺少生效日",
    "unconfirmed": "未确认",
    "before_baseline": "早于基线",
}


class IdentitySegment(NamedTuple):
    """左闭右开的身份区间；保留元组解包兼容。"""
    start: date
    end_exclusive: date
    taxpayer_type: str
    record: dict


def _period_of(value) -> str:
    """把日期或已格式化期间统一成 YYYY-MM，非法期间明确报错。"""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m")
    if isinstance(value, str):
        if len(value) == 7:
            validate_period(value)
            return value
        try:
            return date.fromisoformat(value[:10]).strftime("%Y-%m")
        except ValueError as error:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"期间必须为 YYYY-MM：{value}"}) from error
    return datetime.now().strftime("%Y-%m")


def _as_date(value) -> date:
    """把日期对象或 YYYY-MM-DD 字符串转成 date，非法值明确报错。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as error:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": f"日期必须为 YYYY-MM-DD：{value}"}) from error
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"日期必须为 YYYY-MM-DD：{value}"})


def _period_start(period: str) -> date:
    year, month = validate_period(period)
    return date(year, month, 1)


def _initial_date(account, effective_period=None, effective_date=None) -> date:
    """初始身份生效日：显式日期 > 显式期间月初 > 账本创建日。"""
    if effective_date is not None:
        return _as_date(effective_date)
    if effective_period:
        return _period_start(_period_of(effective_period))
    return _as_date(account.created_at)


def account_creation_period(account) -> str:
    """返回账本创建月份。"""
    return _period_of(account.created_at)


def _history_rows(db: Session, account_id: int):
    """返回账本的身份历史（不预设排序，由调用方按语义排序）。"""
    return db.query(models.TaxpayerTypeHistory).filter(
        models.TaxpayerTypeHistory.account_id == account_id,
    )


def _active_rows(db: Session, account_id: int):
    """未被更正取代的身份记录。"""
    return _history_rows(db, account_id).filter(
        models.TaxpayerTypeHistory.superseded_by_id.is_(None),
    )


def _identity_error(account_id, ref_date: date, reason: str) -> BusinessError:
    # 消息只显示中文标签；英文 reason 保留在 data.reason 供程序判断。
    data = {"account_id": account_id, "ref_date": ref_date.isoformat(),
            "reason": reason, "reason_label": _REASON_LABELS[reason]}
    return BusinessError(code=ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED, data=data)


def _identity_payload(row) -> dict:
    return {
        "record_id": row.id,
        "taxpayer_type_l3": row.taxpayer_type_l3,
        "effective_date": row.effective_date,
        "effective_period": row.effective_period,
        "basis": row.basis or "",
        "confirmation_status": row.confirmation_status,
        "is_initial": bool(row.is_initial),
        "source": "initial" if row.is_initial else "history",
    }


def _identity_row(account_id: int, taxpayer_type: str, effective_date: date, *,
                  basis: str, confirmation_status: str, is_initial: bool,
                  confirmed_at: Optional[datetime] = None):
    """构造身份记录行；生效期间由生效日推导，避免各入口各写一遍。"""
    return models.TaxpayerTypeHistory(
        account_id=account_id,
        taxpayer_type_l3=taxpayer_type,
        effective_period=effective_date.strftime("%Y-%m"),
        effective_date=effective_date,
        basis=basis,
        confirmation_status=confirmation_status,
        confirmed_at=confirmed_at,
        is_initial=is_initial,
    )


def _validate_identity_type(taxpayer_type: Optional[str]) -> None:
    if taxpayer_type not in _IDENTITY_TYPES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "纳税人类型必须是小规模纳税人或一般纳税人",
                  "taxpayer_type": taxpayer_type},
        )


def resolve_identity_record(db: Session, account, ref_date) -> dict:
    """按业务日期解析身份；记录缺生效日、未确认、早于基线或缺失时拒绝猜测。"""
    ref = _as_date(ref_date)
    if account is None:
        raise _identity_error(None, ref, "no_record")
    rows = _active_rows(db, account.id).all()
    if not rows:
        raise _identity_error(account.id, ref, "no_record")
    if any(row.effective_date is None for row in rows):
        raise _identity_error(account.id, ref, "missing_effective_date")
    candidates = [row for row in rows if row.effective_date <= ref]
    if not candidates:
        raise _identity_error(account.id, ref, "before_baseline")
    row = max(candidates, key=lambda item: (item.effective_date, item.id))
    if row.confirmation_status != _CONFIRMED:
        raise _identity_error(account.id, ref, "unconfirmed")
    return _identity_payload(row)


def record_initial_history(db: Session, account, taxpayer_type: Optional[str] = None,
                           effective_period: Optional[str] = None,
                           *, effective_date=None, basis: str = "账本创建"):
    """写入已确认的初始身份记录；已有历史时不改动（存量缺基线走补录流程）。"""
    existing = _history_rows(db, account.id).order_by(
        models.TaxpayerTypeHistory.effective_period.asc(),
        models.TaxpayerTypeHistory.id.asc()).first()
    if existing:
        return existing
    effective = _initial_date(account, effective_period, effective_date)
    chosen_type = taxpayer_type or account.taxpayer_type_l3
    if chosen_type not in _IDENTITY_TYPES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "账本初始纳税人类型缺失，请明确提供小规模或一般纳税人"},
        )
    row = _identity_row(account.id, chosen_type, effective, basis=basis,
                        confirmation_status=_CONFIRMED, is_initial=True,
                        confirmed_at=datetime.now())
    db.add(row)
    db.flush()
    return row


def record_type_change(db: Session, account, new_type: str, *,
                       effective_date=None, basis: Optional[str] = None):
    """记录身份变更：必须带生效日和依据，不合并同月，不原地改已确认记录。"""
    _validate_identity_type(new_type)
    if new_type == account.taxpayer_type_l3:
        return None
    if effective_date is None or not (basis or "").strip():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "记录纳税人身份变更必须提供生效日期和依据"},
        )
    effective = _as_date(effective_date)
    if effective > date.today():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "生效日期不能晚于今天；请在生效日当天或之后登记身份变更"},
        )
    if not _active_rows(db, account.id).first():
        if not account.taxpayer_type_l3:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "账本当前纳税人类型缺失，请先补录初始身份"},
            )
        created = _as_date(account.created_at)
        baseline_date = created if created < effective else effective - timedelta(days=1)
        db.add(_identity_row(
            account.id, account.taxpayer_type_l3, baseline_date,
            basis="变更前身份（推断，待确认）",
            confirmation_status=_UNCONFIRMED, is_initial=True,
        ))
        db.flush()
    if _active_rows(db, account.id).filter(
            models.TaxpayerTypeHistory.effective_date == effective).first():
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": (
                f"{effective.isoformat()} 已有纳税人身份记录；如需更正请使用更正记录")},
        )
    row = _identity_row(account.id, new_type, effective, basis=basis,
                        confirmation_status=_CONFIRMED, is_initial=False,
                        confirmed_at=datetime.now())
    db.add(row)
    account.taxpayer_type_l3 = new_type
    db.flush()
    return row


def correct_identity_record(db: Session, record_id: int, *,
                            account_id: Optional[int] = None,
                            effective_date=None, taxpayer_type: Optional[str] = None,
                            basis: Optional[str] = None):
    """新增更正记录并让旧记录指向它；旧记录的其他字段保持不变。"""
    query = db.query(models.TaxpayerTypeHistory).filter(
        models.TaxpayerTypeHistory.id == record_id)
    if account_id is not None:
        query = query.filter(models.TaxpayerTypeHistory.account_id == account_id)
    record = query.first()
    if record is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"身份记录不存在：编号 {record_id}"})
    if record.superseded_by_id is not None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "该身份记录已被更正，请更正最新记录"})
    _validate_identity_type(taxpayer_type)
    if effective_date is None or not (basis or "").strip():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "更正身份记录必须提供生效日期和依据"},
        )
    effective = _as_date(effective_date)
    if effective > date.today():
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "更正生效日期不能晚于今天；请在生效日当天或之后更正"},
        )
    correction = _identity_row(
        record.account_id, taxpayer_type, effective, basis=basis,
        confirmation_status=_CONFIRMED, is_initial=bool(record.is_initial),
        confirmed_at=datetime.now())
    db.add(correction)
    db.flush()
    record.superseded_by_id = correction.id
    db.flush()
    account = db.query(models.Account).filter(
        models.Account.id == record.account_id).first()
    if account is not None:
        try:
            current = resolve_identity_record(db, account, date.today())
            account.taxpayer_type_l3 = current["taxpayer_type_l3"]
            db.flush()
        except BusinessError:
            pass
    return correction


def identity_segments(db: Session, account, start_date, end_date) -> list[IdentitySegment]:
    """把区间切成左闭右开的身份段；不明边界拒绝猜测。

    属期窗口早于首条身份生效日时，从生效日开始切，不把“账本尚未开始”的
    区间当作身份不明；单个业务日期早于基线仍由 resolve_identity_record 阻断。
    """
    start = _as_date(start_date)
    end = _as_date(end_date)
    if start >= end:
        return []
    rows = _active_rows(db, account.id).all()
    if not rows:
        raise _identity_error(account.id, start, "no_record")
    if any(row.effective_date is None for row in rows):
        raise _identity_error(account.id, start, "missing_effective_date")
    earliest = min(row.effective_date for row in rows)
    effective_start = max(start, earliest)
    if effective_start >= end:
        return []
    boundaries = sorted({
        row.effective_date for row in rows if effective_start < row.effective_date < end})
    segments = []
    points = [effective_start, *boundaries]
    for index, segment_start in enumerate(points):
        segment_end = points[index + 1] if index + 1 < len(points) else end
        record = resolve_identity_record(db, account, segment_start)
        if segments and segments[-1].record["record_id"] == record["record_id"]:
            previous = segments[-1]
            segments[-1] = previous._replace(end_exclusive=segment_end)
        else:
            segments.append(IdentitySegment(
                segment_start, segment_end, record["taxpayer_type_l3"], record))
    return segments


def historical_taxpayer_type_record_by_account(db: Session, account_id: int, ref_date) -> dict:
    """按账本 ID 读取指定期间身份，避免调用方自行查询 ORM。"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    return historical_taxpayer_type_record(db, account, ref_date)


def historical_taxpayer_type_record(db: Session, account, ref_date) -> dict:
    """返回指定日期适用的身份记录；缺有效期或未确认时拒绝猜测。"""
    return resolve_identity_record(db, account, ref_date)


def resolve_historical_taxpayer_type(db: Session, account, ref_date) -> str:
    """返回 ref_date 当日生效的类型；身份不可判定时拒绝猜测。"""
    return historical_taxpayer_type_record(db, account, ref_date)["taxpayer_type_l3"]


def audit_initial_history(db: Session, account_id: Optional[int] = None):
    """按账本检查是否有初始身份记录。"""
    query = db.query(models.Account)
    if account_id is not None:
        query = query.filter(models.Account.id == account_id)
    result = []
    for account in query.order_by(models.Account.id).all():
        creation_period = account_creation_period(account)
        history = _history_rows(db, account.id).order_by(
            models.TaxpayerTypeHistory.effective_period.asc(),
            models.TaxpayerTypeHistory.id.asc()).all()
        earliest = history[0].effective_period if history else None
        if not history:
            status = "auto_backfill"
        elif history[0].is_initial:
            status = "ok"
        else:
            status = "needs_review"
        result.append({
            "account_id": account.id,
            "account_name": account.name,
            "current_type": account.taxpayer_type_l3,
            "creation_period": creation_period,
            "earliest_period": earliest,
            "status": status,
        })
    return result


def backfill_initial_history(db: Session, account_id: int,
                             initial_type: Optional[str] = None,
                             initial_period: Optional[str] = None,
                             apply: bool = False, *, initial_date=None,
                             basis: str = "", confirm: bool = False):
    """补录初始身份；默认未确认，显式 confirm=True 才写已确认。"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    creation_period = account_creation_period(account)
    history = _history_rows(db, account.id).order_by(
        models.TaxpayerTypeHistory.effective_period.asc(),
        models.TaxpayerTypeHistory.id.asc()).all()
    chosen_date = _as_date(initial_date) if initial_date is not None else (
        _period_start(_period_of(initial_period)) if initial_period else None)
    status_value = _CONFIRMED if confirm else _UNCONFIRMED
    base = {
        "account_id": account.id,
        "account_name": account.name,
        "creation_period": creation_period,
        "earliest_period": history[0].effective_period if history else None,
    }
    if not history:
        if initial_type is not None:
            _validate_identity_type(initial_type)
        chosen_type = initial_type or account.taxpayer_type_l3 or "small_scale"
        if chosen_date is None:
            chosen_date = _as_date(account.created_at)
        chosen_basis = basis or "补录初始身份"
        if not apply:
            status = "ready" if (initial_type or initial_period or initial_date) else "auto_backfill"
            return {**base, "status": status, "taxpayer_type_l3": chosen_type,
                    "effective_period": chosen_date.strftime("%Y-%m"),
                    "effective_date": chosen_date,
                    "confirmation_status": status_value}
        row = _identity_row(
            account.id, chosen_type, chosen_date, basis=chosen_basis,
            confirmation_status=status_value, is_initial=True,
            confirmed_at=datetime.now() if confirm else None)
        db.add(row)
        db.flush()
        return {**base, "status": "backfilled", "history_id": row.id,
                "taxpayer_type_l3": row.taxpayer_type_l3,
                "effective_period": row.effective_period,
                "effective_date": row.effective_date,
                "confirmation_status": row.confirmation_status}
    if history[0].is_initial:
        return {**base, "status": "ok"}
    if not initial_type or chosen_date is None:
        return {**base, "status": "needs_review"}
    _validate_identity_type(initial_type)
    earliest = history[0]
    if earliest.effective_date is not None:
        too_late = chosen_date >= earliest.effective_date
        earliest_label = earliest.effective_date.isoformat()
    else:
        too_late = chosen_date.strftime("%Y-%m") >= earliest.effective_period
        earliest_label = earliest.effective_period
    if too_late:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": (
                                f"初始身份生效日 {chosen_date.isoformat()} 必须早于最早变更 "
                                f"{earliest_label}")})
    chosen_basis = basis or "补录初始身份"
    if not apply:
        return {**base, "status": "ready", "taxpayer_type_l3": initial_type,
                "effective_period": chosen_date.strftime("%Y-%m"),
                "effective_date": chosen_date,
                "confirmation_status": status_value}
    row = _identity_row(
        account.id, initial_type, chosen_date, basis=chosen_basis,
        confirmation_status=status_value, is_initial=True,
        confirmed_at=datetime.now() if confirm else None)
    db.add(row)
    db.flush()
    return {**base, "status": "backfilled", "history_id": row.id,
            "taxpayer_type_l3": row.taxpayer_type_l3,
            "effective_period": row.effective_period,
            "effective_date": row.effective_date,
            "confirmation_status": row.confirmation_status}
