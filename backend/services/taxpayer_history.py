"""纳税人身份历史：日级解析、变更、更正与区间切分。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, NamedTuple, Optional

from sqlalchemy.orm import Session

import models
from enums import ACCOUNT_SETUP_TAXPAYER_TYPES, URBAN_TAX_RATE_TIER_VALUES, TaxpayerIdentityConfirmationStatus
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import reads, writes
from utils.period import validate_period

# 建账身份子集只有一份定义（enums.ACCOUNT_SETUP_TAXPAYER_TYPES），
# 注册页下拉、建账校验与合法值提示都取它，不在各处另抄一份清单。
_IDENTITY_TYPES = ACCOUNT_SETUP_TAXPAYER_TYPES

# 建账身份基线：早于此日的业务没有身份依据，整本账都会落进 before_baseline。
# 建账入口（bootstrap /init 与 AccountCreate 默认值）共用这一个常量，不各写一份日期。
INITIAL_IDENTITY_BASELINE_DATE = date(2025, 12, 1)

_CONFIRMED = TaxpayerIdentityConfirmationStatus.CONFIRMED
_UNCONFIRMED = TaxpayerIdentityConfirmationStatus.UNCONFIRMED
_REASON_LABELS = {
    "no_record": "无身份记录",
    "missing_effective_date": "缺少生效日",
    "unconfirmed": "未确认",
    "before_baseline": "早于基线",
    "conflicting_effective_date": "同一有效日存在多个未取代身份记录",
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


def identity_record_payload(row) -> dict:
    """Exact already-selected historical record, including unconfirmed originals.

    For audit/readback of a particular owned record only; choosing identity at a
    business date still requires resolve_identity_record, never a raw record.
    """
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


def latest_declared_period_end(db: Session, account_id: int) -> Optional[date]:
    """既有不可静默改口径的申报快照，取该账套实际申报属期末日。"""
    from models_finance import IncomeTaxDeclaration, VATDeclaration
    latest = None
    for column in (VATDeclaration.period_end, IncomeTaxDeclaration.period_end):
        row = db.query(column).filter_by(account_id=account_id).order_by(column.desc()).first()
        if row and row[0] and (latest is None or row[0] > latest):
            latest = row[0]
    return latest


def require_unsealed_identity_effective_date(db: Session, account_id: int, effective: date) -> None:
    """网页、助手、身份更正/确认共用：不得在已报或已结事实之前改身份。

    保留原 switch 已申报期限制，不重设税务计算规则。已关月份则统一调用
    is_period_closed，而非另抄状态=closed 或从损益金额猜。调用方正式写入
    必须在同一写事务内重新核实；本函数只读，也可以供校验预检使用。
    """
    latest = latest_declared_period_end(db, account_id)
    if latest is not None and effective <= latest:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": (f"生效日期 {effective.isoformat()} 不晚于已申报属期末日 {latest.isoformat()}："
                        "改到这里会让已申报期间的纳税人身份按新口径重算，已申报税额与重算结果会对不上。"
                        "请把生效日改到该属期之后；如果历史申报本身错了，走更正申报。"),
            "field": "effective_date", "effective_date": effective.isoformat(),
            "latest_declared_period_end": latest.isoformat(),
        }, ai_instruction="STOP_RETRYING. 生效日期必须晚于已申报属期末日；历史申报错了须走更正申报，不能靠改身份日期改历史。")
    from models_finance import AccountMove, AccountPeriod
    from operation_result import EntityType
    from services.accounting_periods import get_ledger, is_period_closed, period_label
    ledger = get_ledger(db, account_id)
    if ledger is None:
        return
    candidates = {row[0] for row in db.query(AccountPeriod.date_end).filter(
        AccountPeriod.ledger_id == ledger.id, AccountPeriod.date_end >= effective).all() if row[0] is not None}
    candidates.update(row[0] for row in db.query(AccountMove.date_l1).filter(
        AccountMove.ledger_id == ledger.id, AccountMove.date_l1 >= effective,
        AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
        AccountMove.is_reversal.is_(False), AccountMove.state == "posted").all() if row[0] is not None)
    for day in sorted(candidates):
        if is_period_closed(db, account_id, day):
            raise BusinessError(code=ErrorCode.PERIOD_CLOSED, data={
                "period": period_label(day), "action": "更改纳税人历史身份", "business_date": effective.isoformat(),
            })


def _require_unique_effective_day(db: Session, account_id: int, effective: date, *, excluding=None):
    query = _active_rows(db, account_id).filter(models.TaxpayerTypeHistory.effective_date == effective)
    if excluding is not None:
        query = query.filter(models.TaxpayerTypeHistory.id != excluding)
    if query.first() is not None:
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
            "details": f"{effective.isoformat()} 已有另一条有效纳税人身份记录；请核实原记录，不按编号覆盖"})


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
    latest = max(item.effective_date for item in candidates)
    effective_rows = [item for item in candidates if item.effective_date == latest]
    if len(effective_rows) != 1:
        raise _identity_error(account.id, ref, "conflicting_effective_date")
    row = effective_rows[0]
    if row.confirmation_status != _CONFIRMED:
        raise _identity_error(account.id, ref, "unconfirmed")
    return identity_record_payload(row)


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

    用于检查写入后的 Account 当前投影，或新建账簿 Ledger 的初始配置投影。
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


def validate_identity_change(db: Session, account, new_type: str, effective_date=None, basis=None) -> bool:
    """Pure shared validation for a proposed identity change; no source is fabricated."""
    _validate_identity_type(new_type)
    if effective_date is None or not isinstance(basis, str) or not basis.strip():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "记录纳税人身份变更必须提供生效日期和真实明确的用户/主管机关依据",
            "field": "basis" if not isinstance(basis, str) or not basis.strip() else "effective_date"})
    effective = _as_date(effective_date)
    ensure_effective_date_not_future(effective, field_label="生效日期", action="登记身份变更")
    if new_type == account.taxpayer_type_l3:
        return False
    require_unsealed_identity_effective_date(db, account.id, effective)
    _require_unique_effective_day(db, account.id, effective)
    return True


@writes(models.TaxpayerTypeHistory.taxpayer_type_l3)
@writes(models.Account.taxpayer_type_l3)
def record_type_change(db: Session, account, new_type: str, *,
                       effective_date=None, basis: Optional[str] = None):
    """记录身份变更：必须带生效日和依据，不合并同月，不原地改已确认记录。"""
    from uow import begin_immediate
    begin_immediate(db)
    db.refresh(account)
    if not validate_identity_change(db, account, new_type, effective_date, basis):
        return None
    effective = _as_date(effective_date)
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
    row = _identity_row(account.id, new_type, effective, basis=basis,
                        confirmation_status=_CONFIRMED, is_initial=False,
                        confirmed_at=datetime.now())
    db.add(row)
    db.flush()
    current = resolve_identity_record(db, account, date.today())
    account.taxpayer_type_l3 = current["taxpayer_type_l3"]
    db.flush()
    return row


def prepare_identity_correction(db,record_id,*,account_id,effective_date,taxpayer_type,basis):
    """Read-only scope and sealed-history validation shared by both actual commands."""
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
    # Moving an existing boundary away from a sealed period changes the old
    # period just as much as moving a new boundary into it.
    affected_from = min(record.effective_date, effective) if record.effective_date is not None else effective
    require_unsealed_identity_effective_date(db, record.account_id, affected_from)
    _require_unique_effective_day(db, record.account_id, effective, excluding=record.id)
    return record,effective


@writes(models.TaxpayerTypeHistory.taxpayer_type_l3)
@writes(models.Account.taxpayer_type_l3)
def correct_identity_record(db: Session, record_id: int, *,
                            account_id: Optional[int] = None,
                            effective_date=None, taxpayer_type: Optional[str] = None,
                            basis: Optional[str] = None):
    """Append exact correction; old identity facts unchanged."""
    from uow import begin_immediate
    begin_immediate(db)
    record,effective=prepare_identity_correction(db,record_id,account_id=account_id,effective_date=effective_date,taxpayer_type=taxpayer_type,basis=basis)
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


def prepare_identity_confirmation(db,record_id,*,account_id,basis):
    record=_history_rows(db,account_id).filter_by(id=record_id).one_or_none()
    if record is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':f'身份记录不存在：编号 {record_id}'})
    if record.superseded_by_id is not None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'该身份记录已被更正，请确认最新记录'})
    if record.confirmation_status == _CONFIRMED:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'该身份记录已确认，无需重复确认'})
    if record.effective_date is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'该身份记录缺少生效日期，请先用更正记录补全'})
    if not isinstance(basis,str) or not basis.strip():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'确认身份必须提供实际核实的真实依据，不以原历史推断代替证据。'})
    prepare_identity_correction(db,record.id,account_id=account_id,effective_date=record.effective_date,
                                taxpayer_type=record.taxpayer_type_l3,basis=basis)
    return record


@writes(models.Account.taxpayer_type_l3)
def confirm_identity_record(db: Session, record_id: int, *, account_id: int,basis: Optional[str]=None):
    """Append a newly verified identity version; the inferred original remains as observed."""
    from uow import begin_immediate
    begin_immediate(db)
    original=prepare_identity_confirmation(db,record_id,account_id=account_id,basis=basis)
    return correct_identity_record(db,record_id,account_id=account_id,effective_date=original.effective_date,
                                   taxpayer_type=original.taxpayer_type_l3,basis=basis.strip())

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


def parse_effective_date(raw: Any) -> date:
    """生效日期只接受日级；缺值、只到月份、格式不对都在写库前拒绝。"""
    if not raw:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "生效日期必填（YYYY-MM-DD，必须写明具体生效日）",
                  "field": "effective_date"},
            ai_instruction="STOP_RETRYING. 生效日期必须具体到日，不要用月份或今天顶替。",
        )
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if len(text) == 7:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                "生效日期必须为 YYYY-MM-DD，不接受仅月份 YYYY-MM；"
                "请写明具体生效日，不用 1 号代替"
            ), "field": "effective_date", "value": text},
        )
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"生效日期必须为 YYYY-MM-DD（如 2026-06-17），收到：{text}"
            ), "field": "effective_date", "value": text},
        ) from None
