"""税务申报声明 API — VAT + 附加税申报入口"""

import calendar
from datetime import date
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
from crud.finance.tax_declarations import derive_tax_status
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


def _income_declaration_dict(row: IncomeTaxDeclaration) -> dict:
    return {
        "id": row.id,
        "period": row.period,
        "period_start": row.period_start.isoformat(),
        "period_end": row.period_end.isoformat(),
        "income_type": row.income_type,
        "operating_revenue_l1": row.operating_revenue_l1,
        "operating_cost_l1": row.operating_cost_l1,
        "tax_and_surcharge_l1": row.tax_and_surcharge_l1,
        "operating_expenses_l1": row.operating_expenses_l1,
        "actual_profit_l1": row.actual_profit_l1,
        "tax_rate_l1": row.tax_rate_l1,
        "tax_payable_l1": row.tax_payable_l1,
        "reduction_amount_l1": row.reduction_amount_l1,
        "actual_tax_payable_l1": row.actual_tax_payable_l1,
        "declared_prepaid_cumulative_l1": row.declared_prepaid_cumulative_l1,
        "special_business_prepaid_l1": row.special_business_prepaid_l1,
        "tax_supplement_l1": row.tax_supplement_l1,
        "form_version": row.form_version,
        "source_evidence": row.source_evidence,
        "notes": row.notes,
        "declared_at": row.declared_at.isoformat(),
        "snapshot_at": row.snapshot_at.isoformat(),
        "created_at": row.created_at.isoformat(),
    }


@router.get("/income-tax-declarations", response_model=list[IncomeTaxDeclarationOut])
def list_income_tax_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出企业所得税预缴申报快照"""
    rows = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
    ).order_by(IncomeTaxDeclaration.period.desc()).all()
    return [_income_declaration_dict(row) for row in rows]


def _normalize_status_period(db: Session, account_id: int, tax_type: str, period: str) -> str:
    if tax_type == "income_tax" or "Q" in period:
        if "-Q" in period:
            return period
        year, month = int(period[:4]), int(period[5:7])
        return f"{year}-Q{(month - 1) // 3 + 1}"
    account = get_account(db, account_id)
    if account and account.taxpayer_type_l3 != "general":
        year, month = int(period[:4]), int(period[5:7])
        return f"{year}-Q{(month - 1) // 3 + 1}"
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


def _year_periods(taxpayer_type: str, today: date):
    """生成本年度可申报属期列表 [(period, start_month, end_month, last_day)]。

    小规模按季（含当前进行中的季度），一般纳税人按月（截至当前月）。
    """
    periods = []
    if taxpayer_type == "small_scale":
        current_q = (today.month - 1) // 3 + 1
        for q in range(1, current_q + 1):
            start_month = (q - 1) * 3 + 1
            end_month = q * 3
            last_day = calendar.monthrange(today.year, end_month)[1]
            periods.append((f"{today.year}-Q{q}", start_month, end_month, last_day))
    else:
        for m in range(1, today.month + 1):
            last_day = calendar.monthrange(today.year, m)[1]
            periods.append((f"{today.year}-{m:02d}", m, m, last_day))
    return periods


@router.get("/pending-declarations", response_model=list)
def get_pending_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """查询待申报期间列表（首页待办用）"""
    account = get_account(db, account_id)
    if not account:
        return []

    taxpayer_type = account.taxpayer_type_l3
    if not taxpayer_type:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "纳税人类型未配置，请检查账本设置"},
            ai_instruction="STOP_RETRYING. 请先在账本设置中配置纳税人类型（一般纳税人/小规模纳税人）。",
        )
    today = date.today()

    periods = _year_periods(taxpayer_type, today)
    decl_map = declarations_by_period(db, account_id, [p[0] for p in periods])

    pending = []
    for period, start_month, end_month, last_day in periods:
        deadline_month = end_month + 1
        deadline_year = today.year
        if deadline_month > 12:
            deadline_month -= 12
            deadline_year += 1
        deadline = date(deadline_year, deadline_month, 15)

        vat_decl, sur_decl = decl_map[period]
        status = "pending"
        if sur_decl:
            status = "surcharge_declared"
        elif vat_decl:
            status = "vat_declared"

        pending.append({
            "period": period,
            "period_start": f"{today.year}-{start_month:02d}-01",
            "period_end": f"{today.year}-{end_month:02d}-{last_day}",
            "due_date": deadline.isoformat(),
            "taxpayer_type": taxpayer_type,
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
