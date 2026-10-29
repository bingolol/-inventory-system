"""税务申报声明 API — VAT + 附加税申报入口"""

from datetime import date, timedelta
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id, get_operator
from errors import BusinessError, ErrorCode
from uow import unit_of_work
from commands.base import dispatch
from commands.tax_declaration_commands import DeclareVAT, DeclareSurcharge, DeclareIncomeTax
from crud.base import log_op, get_account
from crud.finance import (
    get_vat_declaration,
    list_vat_declarations,
    declarations_by_period,
)
from crud.finance.tax_declarations import declaration_legacy_period, derive_tax_status
from policy.entity_profile import load_profile
from services.taxpayer_history import identity_segments
from utils.period import month_period_to_quarter
from models_finance import IncomeTaxDeclaration
from schemas.finance import (
    VATDeclarationCreate, VATDeclarationOut,
    SurchargeDeclarationCreate, SurchargeDeclarationOut,
    IncomeTaxDeclarationCreate, IncomeTaxDeclarationOut, TaxDeclarationStatusOut,
    DeclaredPeriodOut,
)

router = APIRouter()


@router.post("/declare", response_model=dict)
def declare_vat(
    body: VATDeclarationCreate,
    force: bool = Query(False, description="覆盖已存在的 VAT 声明"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """提交 VAT 申报声明（锁定快照）"""
    if force:
        existing = get_vat_declaration(db, account_id, body.period)
        if existing:
            # BR-REV: 删除前冲红 vat_transfer_out 凭证，避免 dangling AccountMove 导致 BS 不平
            from finance_integration import reverse_journal
            from utils.period import period_hash
            reverse_journal(
                db, account_id, "vat_transfer_out",
                period_hash(body.period, "vat_xfer"), force=True,
            )
            log_op(db, account_id, "delete", "vat_declaration", existing.id,
                 f"VAT 申报覆盖删除: 期间={body.period}", operator=operator)
            db.delete(existing)
            db.flush()

    with unit_of_work(db):
        result = dispatch(DeclareVAT(
            account_id=account_id,
            operator=operator,
            period=body.period,
            taxpayer_type=body.taxpayer_type,
        ), db)
    return {"ok": True, "data": result}


@router.post("/surcharge-declaration", response_model=dict)
def declare_surcharge(
    body: SurchargeDeclarationCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """录入附加税声明（录入即过账 + 级联修正）"""
    with unit_of_work(db):
        result = dispatch(DeclareSurcharge(
            account_id=account_id,
            operator=operator,
            period=body.period,
            urban_construction_tax_l1=body.urban_construction_tax_l1,
            education_surcharge_l1=body.education_surcharge_l1,
            local_education_surcharge_l1=body.local_education_surcharge_l1,
            notes=body.notes,
        ), db)
    return {"ok": True, "data": result}


@router.post("/income-tax-declaration", response_model=dict)
def declare_income_tax(
    body: IncomeTaxDeclarationCreate,
    force: bool = Query(False, description="覆盖已存在的所得税申报快照"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """提交企业所得税预缴申报声明（A200000 外部申报事实）"""
    with unit_of_work(db):
        result = dispatch(DeclareIncomeTax(
            account_id=account_id,
            operator=operator,
            period=body.period,
            force=force,
            declared_prepaid_cumulative=body.declared_prepaid_cumulative,
            tax_supplement=body.tax_supplement,
            actual_tax_payable=body.actual_tax_payable,
            reduction_amount=body.reduction_amount,
            special_business_prepaid=body.special_business_prepaid,
            form_version=body.form_version,
            source_evidence=body.source_evidence,
            notes=body.notes,
            declared_at=body.declared_at,
        ), db)
    return {"ok": True, "data": result}


@router.get("/income-tax-declarations", response_model=list[IncomeTaxDeclarationOut])
def list_income_tax_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出企业所得税预缴申报快照"""
    rows = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
    ).order_by(IncomeTaxDeclaration.period.desc()).all()
    return [IncomeTaxDeclarationOut.model_validate(row) for row in rows]


def _normalize_status_period(db: Session, account_id: int, tax_type: str, period: str) -> str:
    if tax_type == "income_tax" or "Q" in period:
        return period if "-Q" in period else month_period_to_quarter(period)
    if load_profile(db, account_id).vat_type != "general":
        return month_period_to_quarter(period)
    return period


@router.get("/declaration-status", response_model=list[TaxDeclarationStatusOut])
def get_declaration_status(
    period: str = Query(..., description="YYYY-MM 或 YYYY-Qn"),
    tax_type: str | None = Query(None, pattern="^(vat|surcharge|income_tax)$"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """申报状态派生：未申报 / 已申报未缴 / 已缴清；历史缴款显示未归属数量。"""
    tax_types = [tax_type] if tax_type else ["vat", "surcharge", "income_tax"]
    results = []
    for item in tax_types:
        actual_period = _normalize_status_period(db, account_id, item, period)
        results.append(derive_tax_status(db, account_id, item, actual_period))

    if tax_type is None and results:
        first = results[0]
        if first["unattributed_payment_count"] > 0:
            results.append({
                "tax_type": "unattributed",
                "period": period,
                "status": "未归属",
                "declared_amount": None,
                "paid_amount": first["unattributed_payment_amount"],
                "remaining_amount": None,
                "snapshot_id": None,
                "unattributed_payment_count": first["unattributed_payment_count"],
                "unattributed_payment_amount": first["unattributed_payment_amount"],
            })
    return results


def _month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def _next_month_start(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _quarter_start(value: date) -> date:
    return date(value.year, (value.month - 1) // 3 * 3 + 1, 1)


def _next_quarter_start(value: date) -> date:
    start = _quarter_start(value)
    month = start.month + 3
    return date(start.year + (month - 1) // 12, (month - 1) % 12 + 1, 1)


def _year_periods(db: Session, account_id: int, today: date):
    """按身份历史生成 [年初, 今天] 内已开始的申报属期。

    小规模段按季度、一般纳税人段按月；区间按身份边界截断，
    同类型相邻记录合并后再切，避免同一属期被拆成两段。
    """
    account = get_account(db, account_id)
    if not account:
        return []
    year_start = date(today.year, 1, 1)
    year_end = date(today.year + 1, 1, 1)
    merged = []
    for segment_start, segment_end, taxpayer_type, _record in identity_segments(
            db, account, year_start, year_end):
        if merged and merged[-1][2] == taxpayer_type and merged[-1][1] == segment_start:
            merged[-1] = (merged[-1][0], segment_end, taxpayer_type)
        else:
            merged.append((segment_start, segment_end, taxpayer_type))

    periods = {}
    for segment_start, segment_end, taxpayer_type in merged:
        is_small = taxpayer_type == "small_scale"
        cursor = _quarter_start(segment_start) if is_small else _month_start(segment_start)
        advance = _next_quarter_start if is_small else _next_month_start
        while cursor < segment_end:
            boundary = advance(cursor)
            overlap_start = max(segment_start, cursor)
            overlap_end = min(segment_end, boundary)
            if overlap_start < overlap_end and overlap_start <= today:
                label = (f"{cursor.year}-Q{(cursor.month - 1) // 3 + 1}" if is_small
                         else f"{cursor.year}-{cursor.month:02d}")
                item = {
                    "period": label,
                    "period_start": overlap_start,
                    "period_end": overlap_end - timedelta(days=1),
                    "calendar_end": boundary - timedelta(days=1),
                    "taxpayer_type": taxpayer_type,
                }
                existing = periods.get(label)
                if existing and (
                        existing["period_start"], existing["period_end"]) != (
                        item["period_start"], item["period_end"]):
                    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
                        f"属期 {label} 内身份多次切换，无法生成唯一申报区间；请核对身份历史")})
                periods[label] = item
            cursor = boundary
    return sorted(periods.values(), key=lambda item: item["period_start"])


@router.get("/pending-declarations", response_model=list)
def get_pending_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """查询待申报期间列表（首页待办用）；身份不明时返回可读阻断，不猜类型。"""
    account = get_account(db, account_id)
    if not account:
        return []

    today = date.today()
    periods = _year_periods(db, account_id, today)
    decl_map = declarations_by_period(db, account_id, [p["period"] for p in periods])

    pending = []
    for item in periods:
        calendar_end = item["calendar_end"]
        deadline_month = calendar_end.month + 1
        deadline_year = calendar_end.year
        if deadline_month > 12:
            deadline_month -= 12
            deadline_year += 1
        deadline = date(deadline_year, deadline_month, 15)

        vat_decl, sur_decl = decl_map[item["period"]]
        status = "pending"
        if sur_decl:
            status = "surcharge_declared"
        elif vat_decl:
            status = "vat_declared"

        pending.append({
            "period": item["period"],
            "period_start": item["period_start"].isoformat(),
            "period_end": item["period_end"].isoformat(),
            "due_date": deadline.isoformat(),
            "taxpayer_type": item["taxpayer_type"],
            "vat_declared": vat_decl is not None,
            "surcharge_declared": sur_decl is not None,
            "status": status,
        })

    return pending


@router.get("/declarations", response_model=list)
def list_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出所有 VAT 声明"""
    decls = list_vat_declarations(db, account_id)
    decl_map = declarations_by_period(db, account_id, [d.period for d in decls])
    results = []
    for d in decls:
        sur = decl_map[d.period][1]
        results.append({
            "id": d.id,
            "period": d.period,
            "taxpayer_type": d.taxpayer_type,
            "period_start": d.period_start.isoformat() if d.period_start else None,
            "period_end": d.period_end.isoformat() if d.period_end else None,
            "legacy_period": declaration_legacy_period(db, account_id, d),
            "vat_payable_l1": float(d.vat_payable_l1),
            "total_revenue_l1": float(d.total_revenue_l1),
            "snapshot_at": d.snapshot_at.isoformat() if d.snapshot_at else None,
            "surcharge_declared": sur is not None,
            "surcharge_total": float(sur.total_l1) if sur else 0,
            "urban_construction_tax_l1": float(sur.urban_construction_tax_l1) if sur else 0,
            "education_surcharge_l1": float(sur.education_surcharge_l1) if sur else 0,
            "local_education_surcharge_l1": float(sur.local_education_surcharge_l1) if sur else 0,
        })
    return results
