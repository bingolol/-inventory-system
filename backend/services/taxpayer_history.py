"""纳税人身份历史：日级解析、变更、更正与区间切分。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import NamedTuple, Optional

from sqlalchemy.orm import Session

import models
from enums import ACCOUNT_SETUP_TAXPAYER_TYPES, URBAN_TAX_RATE_TIER_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import reads, writes
from utils.period import validate_period

# 建账身份子集只有一份定义（enums.ACCOUNT_SETUP_TAXPAYER_TYPES），
# 注册页下拉、建账校验与合法值提示都取它，不在各处另抄一份清单。
_IDENTITY_TYPES = ACCOUNT_SETUP_TAXPAYER_TYPES

# 建账身份基线：早于此日的业务没有身份依据，整本账都会落进 before_baseline。
# 建账入口（bootstrap /init 与 AccountCreate 默认值）共用这一个常量，不各写一份日期。
INITIAL_IDENTITY_BASELINE_DATE = date(2025, 12, 1)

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
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"期间必须为 YYYY-MM：{value}"})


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


def ensure_effective_date_not_future(effective: date, *, field_label: str,
                                     action: str) -> None:
    """生效日期统一判定：未来生效日一律拒绝（VALIDATION_ERROR）。

    建账基线（schema 入口）、登记变更、更正记录共用这一判定与错误形态；
    “今天”只从 policy/business_date 的测试时钟入口取，调用方不得自带
    `> date.today()` 比较另写一套。
    """
    # policy 包的 __init__ 会反向导入本模块，只能在调用时局部导入以避开循环引用。
    from policy.business_date import is_future_business_date

    if is_future_business_date(effective):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{field_label}不能晚于今天；请在生效日当天或之后{action}"},
        )


@reads(models.TaxpayerTypeHistory.taxpayer_type_l3)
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


def resolve_identity_for_period(db: Session, account, start_date, end_date) -> dict:
    """按期间起点解析；起点早于基线且期间与基线有交集时按首条生效日解析。"""
    start = _as_date(start_date)
    end = _as_date(end_date)
    try:
        return resolve_identity_record(db, account, start)
    except BusinessError as error:
        if (error.code == ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
                and (error.data or {}).get("reason") == "before_baseline"):
            rows = _active_rows(db, account.id).filter(
                models.TaxpayerTypeHistory.effective_date.isnot(None)).all()
            if rows:
                earliest = min(row.effective_date for row in rows)
                if earliest <= end:
                    return resolve_identity_record(db, account, earliest)
        raise


def resolve_identity_for_period_by_account(db: Session, account_id: int,
                                           start_date, end_date) -> dict:
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    return resolve_identity_for_period(db, account, start_date, end_date)


def recorded_taxpayer_type(account):
    """读账本当前记录身份的唯一出口（写入链路与回显用，取列值不按历史解析）。

    列值由写入服务（record_type_change / confirm / correct）与
    resolve_identity_record(今天) 保持同步；业务决策必须按业务日期走
    resolve_identity_record（G-36），直读 Account.taxpayer_type_l3 只允许出现在
    解析器等白名单位置。
    """
    return account.taxpayer_type_l3


def validate_initial_tax_fields(taxpayer_type: str, urban_tax_rate_tier: str) -> None:
    """建账入口的两问校验：纳税人类型与城建税档次必须显式给且合法。

    两个答案直接决定计税身份（1%/13%）与城建税档次（7%/5%/1%），
    所有建账入口（register / auto-login / bootstrap /init）共用。
    """
    if taxpayer_type not in _IDENTITY_TYPES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"纳税人类型只能是 {legal_values_text(_IDENTITY_TYPES)}，收到：{taxpayer_type}"},
        )
    if urban_tax_rate_tier not in URBAN_TAX_RATE_TIER_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"城建税档次只能是 {legal_values_text(URBAN_TAX_RATE_TIER_VALUES)}，收到：{urban_tax_rate_tier}"},
        )


@writes(models.TaxpayerTypeHistory.taxpayer_type_l3)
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
    # 初始身份生效日与变更/更正共用同一未来日判定：基线晚于今天会把整本账
    # 落进 before_baseline，这里显式拒绝而不是留到解析时报“早于基线”。
    ensure_effective_date_not_future(
        effective, field_label="初始身份生效日期", action="建账")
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


@writes(models.TaxpayerTypeHistory.taxpayer_type_l3)
@writes(models.Account.taxpayer_type_l3)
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
    ensure_effective_date_not_future(effective, field_label="生效日期", action="登记身份变更")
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
    db.flush()
    current = resolve_identity_record(db, account, date.today())
    account.taxpayer_type_l3 = current["taxpayer_type_l3"]
    db.flush()
    return row


@writes(models.TaxpayerTypeHistory.taxpayer_type_l3)
@writes(models.Account.taxpayer_type_l3)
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
    ensure_effective_date_not_future(effective, field_label="更正生效日期", action="更正")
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


def list_identity_records(db: Session, account_id: int) -> list[dict]:
    """列出账本全部身份记录（含未确认与已被更正），按生效日、编号排序。"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    rows = _history_rows(db, account_id).order_by(
        models.TaxpayerTypeHistory.effective_date.asc(),
        models.TaxpayerTypeHistory.id.asc()).all()
    return [{
        "id": row.id,
        "taxpayer_type": row.taxpayer_type_l3,
        "effective_date": row.effective_date,
        "effective_period": row.effective_period,
        "basis": row.basis or "",
        "confirmation_status": row.confirmation_status,
        "confirmed_at": row.confirmed_at,
        "is_initial": bool(row.is_initial),
        "superseded_by_id": row.superseded_by_id,
    } for row in rows]


@writes(models.Account.taxpayer_type_l3)
def confirm_identity_record(db: Session, record_id: int, *, account_id: int):
    """确认未确认的身份记录；确认后按今天重算账本当前类型。

    已被更正或已确认的记录不能再次确认；缺生效日的旧记录需先更正补全。
    """
    record = db.query(models.TaxpayerTypeHistory).filter(
        models.TaxpayerTypeHistory.id == record_id,
        models.TaxpayerTypeHistory.account_id == account_id,
    ).first()
    if record is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"身份记录不存在：编号 {record_id}"})
    if record.superseded_by_id is not None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "该身份记录已被更正，请确认最新记录"})
    if record.confirmation_status == _CONFIRMED:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "该身份记录已确认，无需重复确认"})
    if record.effective_date is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "该身份记录缺少生效日期，请先用更正记录补全"})
    record.confirmation_status = _CONFIRMED
    record.confirmed_at = datetime.now()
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
    return record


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
