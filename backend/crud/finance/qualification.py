"""小微资格期间事实 CRUD — 录入换算与唯一键守卫

资产录入换算：值 + 单位（元/万元）成对传入，万元 ×10000 换算成元落库，
asset_input_text 原样保留原表表述（未传时按 值+单位 组装）。缺一即拒
（schema 层已拦，这里兜底防御）。重复录入（同口径同所属期）先查后插给
友好 409，DB 层另有部分唯一索引兜底（SQLite 对 NULL 不去重，年度行由
uq_qualification_fact_annual 拦）。
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from enums import ASSET_INPUT_UNIT_WAN_YUAN, ASSET_INPUT_UNIT_YUAN
from errors import BusinessError, ErrorCode
from models_finance import EntityQualificationFact
from schemas.qualification import QualificationFactCreate, QualificationFactUpdate
from utils import Q2
from utils.price import ROUND_HALF_UP

_UNIT_TEXT = "、".join((ASSET_INPUT_UNIT_YUAN, ASSET_INPUT_UNIT_WAN_YUAN))


def get_qualification_fact(db: Session, account_id: int, fact_id: int) -> EntityQualificationFact:
    row = db.query(EntityQualificationFact).filter(
        EntityQualificationFact.account_id == account_id,
        EntityQualificationFact.id == fact_id,
    ).first()
    if row is None:
        raise BusinessError(code=ErrorCode.QUALIFICATION_FACT_NOT_FOUND,
                            data={"fact_id": fact_id})
    return row


def list_qualification_facts(db: Session, account_id: int):
    """按 年度/口径/季度 排序列出全部资格事实行（前端管理列表用）。"""
    return db.query(EntityQualificationFact).filter(
        EntityQualificationFact.account_id == account_id,
    ).order_by(
        EntityQualificationFact.year.desc(),
        EntityQualificationFact.caliber,
        EntityQualificationFact.quarter,
    ).all()


def convert_asset_input(value: Decimal | None, unit: str | None) -> Decimal | None:
    """值 + 单位（元/万元）→ 元。任一缺失或单位不合法都明确报错，不猜。"""
    if value is None:
        return None
    if unit == ASSET_INPUT_UNIT_WAN_YUAN:
        return (Decimal(str(value)) * Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
    if unit == ASSET_INPUT_UNIT_YUAN:
        return Decimal(str(value)).quantize(Q2, rounding=ROUND_HALF_UP)
    raise BusinessError(
        code=ErrorCode.QUALIFICATION_ASSET_INPUT_INVALID,
        data={"details": f"资产单位只接受 {_UNIT_TEXT}，收到 {unit!r}"},
    )


def _build_asset_text(value, unit, text: str | None) -> str | None:
    """原表表述：显式传入优先；未传时按 值+单位 组装（如 0.18万元）。"""
    if text is not None and str(text).strip():
        return str(text).strip()
    if value is None or unit is None:
        return None
    return f"{value}{unit}"


def _duplicate_detail(row: EntityQualificationFact) -> str:
    period = f"{row.year}年度" if row.quarter is None else f"{row.year}Q{row.quarter}"
    return f"已存在行 ID={row.id}（{period}，{row.caliber}）"


def ensure_period_unique(db: Session, account_id: int, caliber: str, year: int,
                         quarter: int | None, exclude_id: int | None = None):
    """同口径同所属期唯一预检。crud 落库前与命令层校验步骤共用这一处判据。"""
    query = db.query(EntityQualificationFact).filter(
        EntityQualificationFact.account_id == account_id,
        EntityQualificationFact.caliber == caliber,
        EntityQualificationFact.year == year,
    )
    if quarter is None:
        query = query.filter(EntityQualificationFact.quarter.is_(None))
    else:
        query = query.filter(EntityQualificationFact.quarter == quarter)
    if exclude_id is not None:
        query = query.filter(EntityQualificationFact.id != exclude_id)
    existing = query.first()
    if existing is not None:
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_FACT_DUPLICATE,
            data={"details": _duplicate_detail(existing),
                  "existing_fact_id": existing.id,
                  "caliber": caliber, "year": year, "quarter": quarter},
        )


def require_unsealed_qualification_period(db,account_id,caliber,year,quarter):
    """Use the same actual qualification caliber selector as monthly and filing engines."""
    from datetime import date
    from models_finance import IncomeTaxDeclaration
    from policy.qualification import resolve_caliber_for_date
    from services.accounting_periods import is_period_closed
    period=f'{year}' if quarter is None else f'{year}-Q{quarter}'
    # Any extant original filing snapshot is sealed evidence, even if a newer version exists.
    if db.query(IncomeTaxDeclaration.id).filter_by(account_id=account_id,period=period).first():
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'该资格来源对应已有所得税申报，不能普通增删改历史依据；先另存真实证明并走正式更正。','period':period})
    for month in range(1,13):
        day=date(year,month,1)
        if resolve_caliber_for_date(day)==(caliber,quarter) and is_period_closed(db,account_id,day):
            raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={'period':day.strftime('%Y-%m'),'action':'普通改动历史小微资格依据','business_date':day.isoformat()})


def create_qualification_fact(db: Session, account_id: int,
                              data: QualificationFactCreate) -> EntityQualificationFact:
    require_unsealed_qualification_period(db,account_id,data.caliber,data.year,data.quarter)
    ensure_period_unique(db, account_id, data.caliber, data.year, data.quarter)
    row = EntityQualificationFact(
        account_id=account_id,
        caliber=data.caliber,
        year=data.year,
        quarter=data.quarter,
        employee_count=data.employee_count,
        total_assets_yuan=convert_asset_input(data.asset_input_value, data.asset_input_unit),
        asset_input_text=_build_asset_text(data.asset_input_value, data.asset_input_unit,
                                           data.asset_input_text),
        asset_input_unit=data.asset_input_unit,
        industry_restricted=data.industry_restricted,
        industry_source=data.industry_source,
        small_micro_declared=data.small_micro_declared,
        source_file=data.source_file,
        source_location=data.source_location,
        verify_status=data.verify_status,
        verify_note=data.verify_note,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as error:
        # 部分唯一索引兜底（并发窗口）：转成业务错误，不静默覆盖
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_FACT_DUPLICATE,
            data={"details": "同口径同所属期的资格事实行已存在（唯一索引拦截）"},
        ) from error
    return row


def update_qualification_fact(db: Session, account_id: int, fact_id: int,
                              data: QualificationFactUpdate) -> EntityQualificationFact:
    row = get_qualification_fact(db, account_id, fact_id)
    require_unsealed_qualification_period(db,account_id,row.caliber,row.year,row.quarter)
    require_unsealed_qualification_period(db,account_id,data.caliber,data.year,data.quarter)
    ensure_period_unique(db, account_id, data.caliber, data.year, data.quarter,
                         exclude_id=fact_id)
    row.caliber = data.caliber
    row.year = data.year
    row.quarter = data.quarter
    row.employee_count = data.employee_count
    row.total_assets_yuan = convert_asset_input(data.asset_input_value, data.asset_input_unit)
    row.asset_input_text = _build_asset_text(data.asset_input_value, data.asset_input_unit,
                                             data.asset_input_text)
    row.asset_input_unit = data.asset_input_unit
    row.industry_restricted = data.industry_restricted
    row.industry_source = data.industry_source
    row.small_micro_declared = data.small_micro_declared
    row.source_file = data.source_file
    row.source_location = data.source_location
    row.verify_status = data.verify_status
    row.verify_note = data.verify_note
    try:
        db.flush()
    except IntegrityError as error:
        raise BusinessError(
            code=ErrorCode.QUALIFICATION_FACT_DUPLICATE,
            data={"details": "同口径同所属期的资格事实行已存在（唯一索引拦截）"},
        ) from error
    return row


def delete_qualification_fact(db: Session, account_id: int, fact_id: int) -> int:
    row=get_qualification_fact(db,account_id,fact_id)
    require_unsealed_qualification_period(db,account_id,row.caliber,row.year,row.quarter)
    db.delete(row)
    db.flush()
    return fact_id
