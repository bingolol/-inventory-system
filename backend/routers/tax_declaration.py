"""税务申报声明 API — VAT + 附加税申报入口"""

from __future__ import annotations

from datetime import date, timedelta
from typing import List
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id, get_operator
from enums import (
    DECLARATION_TAX_TYPE_PATTERN, DECLARATION_TAX_TYPE_VALUES,
    PAYMENT_TAX_TYPE_PATTERN, TaxpayerType,
)
from errors import BusinessError, ErrorCode, legal_values_text
from commands.base import dispatch
from commands.tax_declaration_commands import DeclareVAT, DeclareSurcharge, DeclareIncomeTax
from commands.tax_payment_registration_commands import (
    ConvertTaxPaymentRegistration, CorrectTaxPaymentRegistration, RegisterTaxPayment,
)
from crud.base import log_op, get_account
from crud.finance import (
    get_vat_declaration,
    list_vat_declarations,
    declarations_by_period,
)
from crud.finance.tax_declarations import derive_tax_status
from services.taxpayer_history import identity_segments
from services.vat_periods import declaration_periods_for_window, is_legacy_period
from utils.period import (
    month_period_of, month_period_to_quarter, month_start, next_month_start,
    next_quarter_start, parse_period_bounds, quarter_period_of, quarter_start,
)
from models_finance import IncomeTaxDeclaration, SurchargeDeclaration, TaxPaymentRegistration
from schemas.finance import (
    VATDeclarationOut,
    SurchargeDeclarationOut,
    IncomeTaxDeclarationOut, TaxDeclarationStatusOut,
    DeclaredPeriodOut,
    TaxPaymentRegistrationCreate, TaxPaymentRegistrationOut, TaxPaymentRegistrationUpdate,
    TaxPaymentRegistrationConvertIn,
)
from services.finance_entry import (
    build_income_tax_declaration,
    build_surcharge_declaration,
    build_vat_declaration,
)
from operation_result import EntityType

router = APIRouter()


@router.post("/declare", response_model=dict)
def declare_vat(
    body: dict = Body(...),
    force: bool = Query(False, description="覆盖已存在的 VAT 声明"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """提交 VAT 申报声明（锁定快照）

    declared_vat_l1/declared_at/source_evidence 可选：实际申报数 + 证据来源 + 实际申报日期；
    不传=缺证（declared_vat_l1 留空标待核），缴款基准回落计算建议值。传 force 覆盖重建。
    """
    request = build_vat_declaration(body)
    # 覆盖删除与凭证冲红都在命令层：路由只 dispatch，不直调冲红原语
    result = dispatch(DeclareVAT(
        account_id=account_id,
        operator=operator,
        period=request.period,
        taxpayer_type=request.taxpayer_type,
        declared_vat_l1=request.declared_vat_l1,
        declared_at=request.declared_at,
        source_evidence=request.source_evidence,
        force=force,
    ), db)
    return {"ok": True, "data": result}


@router.post("/surcharge-declaration", response_model=dict)
def declare_surcharge(
    body: dict = Body(...),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """录入附加税声明（录入即过账 + 级联修正）

    declared_at 可选：实际申报日期；不传=缺证，declared_at 留空并标待核。
    """
    request = build_surcharge_declaration(body)
    result = dispatch(DeclareSurcharge(
        account_id=account_id,
        operator=operator,
        period=request.period,
        urban_construction_tax_l1=request.urban_construction_tax_l1,
        education_surcharge_l1=request.education_surcharge_l1,
        local_education_surcharge_l1=request.local_education_surcharge_l1,
        notes=request.notes,
        declared_at=request.declared_at,
        source_evidence=request.source_evidence,
    ), db)
    return {"ok": True, "data": result}


@router.get("/surcharge-declarations", response_model=List[SurchargeDeclarationOut])
def list_surcharge_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出附加税申报声明（declared_at=实际申报日可空，created_at=录入时间）"""
    rows = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == account_id,
    ).order_by(SurchargeDeclaration.id.desc()).all()
    return [SurchargeDeclarationOut.model_validate(row) for row in rows]


@router.post("/income-tax-declaration", response_model=dict)
def declare_income_tax(
    body: dict = Body(...),
    force: bool = Query(False, description="覆盖已存在的所得税申报快照"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """提交企业所得税申报快照（官方申报事实：季度预缴 A200000 / 年度汇算清缴 A100000）

    官方金额字段（实际应纳/累计已预缴/减免/应补退/特定业务预缴）传入即原样保存为
    外部申报事实；不传保持为空并标缺项待核，不由账本测算顶替。官方字段齐全时按
    官方字段自洽核验应补公式，矛盾即拒；系统测算只在响应 system_estimate 单列。
    已存在同属期快照返回 409，覆盖须用户明确确认后传 force=true（删旧留审计）；
    不为匹配缴款修改历史数值。
    """
    request = build_income_tax_declaration(body)
    result = dispatch(DeclareIncomeTax(
        account_id=account_id,
        operator=operator,
        period=request.period,
        force=force,
        declared_prepaid_cumulative=request.declared_prepaid_cumulative,
        tax_supplement=request.tax_supplement,
        actual_tax_payable=request.actual_tax_payable,
        reduction_amount=request.reduction_amount,
        special_business_prepaid=request.special_business_prepaid,
        form_version=request.form_version,
        source_evidence=request.source_evidence,
        notes=request.notes,
        declared_at=request.declared_at,
    ), db)
    return {"ok": True, "data": result}


@router.get("/income-tax-declarations", response_model=List[IncomeTaxDeclarationOut])
def list_income_tax_declarations(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出企业所得税预缴申报快照"""
    rows = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
    ).order_by(IncomeTaxDeclaration.period.desc()).all()
    return [IncomeTaxDeclarationOut.model_validate(row) for row in rows]


_STATUS_PERIOD_MESSAGE = "申报属期必须为 YYYY、YYYY-Qn 或 YYYY-MM，如 2025 / 2026-Q2 / 2026-06"


def _status_window(period: str):
    """校验查询属期并返回左闭右开的日历窗口。"""
    try:
        start, end = parse_period_bounds(period)
    except BusinessError as error:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": _STATUS_PERIOD_MESSAGE}) from error
    return start, end + timedelta(days=1)


def _declaration_periods_for_window(db: Session, account_id: int,
                                    start: date, end_exclusive: date):
    """列出查询窗口内身份段适用的申报属期（与核对引擎共用同一套段切分）。

    小规模段按季度、一般纳税人段按月；区间取完整属期（不是窗口交集），
    例如查询 2026-06 时 Q2 小规模仍是 4/1–6/16。段切分唯一入口在
    services.vat_periods.declaration_periods_for_window，这里只做薄封装。
    """
    return declaration_periods_for_window(db, account_id, start, end_exclusive)


def _status_row(db: Session, account_id: int, tax_type: str, declaration: dict):
    row = derive_tax_status(db, account_id, tax_type, declaration["period"])
    row.update({
        "period_start": declaration["period_start"],
        "period_end": declaration["period_end"],
        "taxpayer_type": declaration["taxpayer_type"],
    })
    return row


@router.get("/declaration-status", response_model=List[TaxDeclarationStatusOut])
def get_declaration_status(
    period: str = Query(..., description="YYYY-MM 或 YYYY-Qn"),
    tax_type: str | None = Query(None, pattern=DECLARATION_TAX_TYPE_PATTERN),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """申报状态派生：按查询窗口内的已确认身份段返回每个适用申报属期。"""
    start, end_exclusive = _status_window(period)
    tax_types = [tax_type] if tax_type else list(DECLARATION_TAX_TYPE_VALUES)
    results = []
    for item in tax_types:
        if item == "income_tax":
            income_period = period if "-Q" in period else month_period_to_quarter(period)
            income_start, income_end = _status_window(income_period)
            results.append(_status_row(db, account_id, item, {
                "period": income_period,
                "period_start": income_start,
                "period_end": income_end - timedelta(days=1),
                "taxpayer_type": None,
            }))
            continue
        for declaration in _declaration_periods_for_window(
                db, account_id, start, end_exclusive):
            results.append(_status_row(db, account_id, item, declaration))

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
        is_small = taxpayer_type == TaxpayerType.SMALL_SCALE
        cursor = quarter_start(segment_start) if is_small else month_start(segment_start)
        advance = next_quarter_start if is_small else next_month_start
        while cursor < segment_end:
            boundary = advance(cursor)
            overlap_start = max(segment_start, cursor)
            overlap_end = min(segment_end, boundary)
            if overlap_start < overlap_end and overlap_start <= today:
                label = (quarter_period_of(cursor) if is_small else month_period_of(cursor))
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
            "legacy_period": is_legacy_period(db, account_id, d),
            "vat_payable_l1": float(d.vat_payable_l1),
            "declared_vat_l1": float(d.declared_vat_l1) if d.declared_vat_l1 is not None else None,
            "vat_declared_at": d.declared_at.isoformat() if d.declared_at else None,
            "vat_verification_status": d.verification_status,
            "vat_source_evidence": d.source_evidence,
            # NULL = 本列上线前的存量快照，版本未记录（不是「旧表」的断言）
            "form_version": d.form_version,
            "total_revenue_l1": float(d.total_revenue_l1),
            "snapshot_at": d.snapshot_at.isoformat() if d.snapshot_at else None,
            "surcharge_declared": sur is not None,
            "surcharge_total": float(sur.total_l1) if sur else 0,
            "urban_construction_tax_l1": float(sur.urban_construction_tax_l1) if sur else 0,
            "education_surcharge_l1": float(sur.education_surcharge_l1) if sur else 0,
            "local_education_surcharge_l1": float(sur.local_education_surcharge_l1) if sur else 0,
            "surcharge_declared_at": sur.declared_at.isoformat() if sur and sur.declared_at else None,
            "surcharge_verification_status": sur.verification_status if sur else None,
            "surcharge_source_evidence": sur.source_evidence if sur else "",
            "surcharge_notes": sur.notes if sur else "",
        })
    return results


# ── 缴款登记（事实层，登记≠过账）──

@router.post("/payment-registrations", response_model=dict)
def create_payment_registration(
    body: TaxPaymentRegistrationCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """登记一笔外部缴款事实（登记≠过账）

    未核实字段留空并记入 unverified_fields（字段级待核）；幂等键同账本唯一，
    重复提交返回原登记。不生成凭证、不写 Payment，转付款由 T2 命令承接。
    """
    result = dispatch(RegisterTaxPayment(
        account_id=account_id,
        operator=operator,
        tax_type=body.tax_type,
        tax_period=body.tax_period,
        amount_l1=body.amount_l1,
        declared_amount_l1=body.declared_amount_l1,
        tax_office_query_date_l1=body.tax_office_query_date_l1,
        personal_payment_date_l1=body.personal_payment_date_l1,
        payer_name_l1=body.payer_name_l1,
        source_evidence=body.source_evidence,
        declared_source_evidence=body.declared_source_evidence,
        declared_date=body.declared_date,
        idempotency_key=body.idempotency_key,
    ), db)
    return {"ok": True, "data": result}


@router.get("/payment-registrations", response_model=List[TaxPaymentRegistrationOut])
def list_payment_registrations(
    tax_type: str | None = Query(None, pattern=PAYMENT_TAX_TYPE_PATTERN),
    tax_period: str | None = Query(None, description="属期过滤: YYYY-MM / YYYY-Qn / YYYY"),
    status: str | None = Query(None, pattern="^(registered|converted)$"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列出缴款登记（tax_type/period/status 过滤，id 倒序）"""
    query = db.query(TaxPaymentRegistration).filter(
        TaxPaymentRegistration.account_id == account_id,
    )
    if tax_type:
        query = query.filter(TaxPaymentRegistration.tax_type == tax_type)
    if tax_period:
        query = query.filter(TaxPaymentRegistration.tax_period == tax_period)
    if status:
        query = query.filter(TaxPaymentRegistration.status == status)
    rows = query.order_by(TaxPaymentRegistration.id.desc()).all()
    return [TaxPaymentRegistrationOut.model_validate(row) for row in rows]


@router.patch("/payment-registrations/{registration_id}", response_model=dict)
def correct_payment_registration(
    registration_id: int,
    body: TaxPaymentRegistrationUpdate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """核实订正：填值并移出 unverified_fields；不支持清空与删除（事实层只增改）"""
    result = dispatch(CorrectTaxPaymentRegistration(
        account_id=account_id,
        operator=operator,
        registration_id=registration_id,
        changes=body.model_dump(exclude_unset=True),
    ), db)
    return {"ok": True, "data": result}


@router.post("/payment-registrations/{registration_id}/convert", response_model=dict)
def convert_payment_registration(
    registration_id: int,
    body: TaxPaymentRegistrationConvertIn | None = None,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """核实转正：已核实的登记行生成正式缴款（Payment + 个人垫付 + 凭证）

    转正条件由登记行事实派生：verified（unverified_fields 空）且实缴与申报快照
    等额；等额不平拒绝转正并提示走差异流程。已转正的登记行重复转正返回原缴款，
    同一登记行只生成一张凭证。
    """
    result = dispatch(ConvertTaxPaymentRegistration(
        account_id=account_id,
        operator=operator,
        registration_id=registration_id,
    ), db)
    return {"ok": True, "data": result}


# ── 业务信息表（公告 2026 年第 24 号，2027-01-01 起）──

_VAT_INFO_FIELDS = (
    "filing_item", "filing_frequency", "declaration_type", "consolidation",
    "taxpayer_qualification", "business_types", "special_taxpayer_types",
    "policy_types", "notes",
)


def _business_info_payload(record) -> dict:
    """把 ORM 行转成响应体，并标出未采集字段。"""
    missing = [name for name in _VAT_INFO_FIELDS if getattr(record, name, None) is None]
    return {
        "account_id": record.account_id,
        "period": record.period,
        "filing_item": record.filing_item,
        "filing_frequency": record.filing_frequency,
        "declaration_type": record.declaration_type,
        "consolidation": record.consolidation,
        "taxpayer_qualification": record.taxpayer_qualification,
        "taxpayer_qualification_effective_from": (
            record.taxpayer_qualification_effective_from.isoformat()
            if record.taxpayer_qualification_effective_from else None),
        "taxpayer_qualification_source": record.taxpayer_qualification_source,
        "business_types": record.business_types,
        "special_taxpayer_types": record.special_taxpayer_types,
        "policy_types": record.policy_types,
        "notes": record.notes or "",
        "missing_fields": missing,
    }


@router.get("/business-info", response_model=dict)
def get_business_info(
    period: str = Query(..., description="税款所属期，如 2027-Q1"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """读业务信息表。未采集返回 data=None 与未采集字段清单——不返回默认值。"""
    from crud.vat_business_info import get_business_info as _get
    record = _get(db, account_id, period)
    if record is None:
        return {
            "ok": True,
            "data": None,
            "missing_fields": list(_VAT_INFO_FIELDS),
            "note": "该属期尚未采集业务信息表；未采集不等于「非汇总纳税」「内销业务」",
        }
    return {"ok": True, "data": _business_info_payload(record)}


@router.put("/business-info", response_model=dict)
def upsert_business_info(
    body: dict = Body(...),
    period: str = Query(..., description="税款所属期，如 2027-Q1"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """录入/更新业务信息表。只写传入字段，未传的保持原值（不覆盖成默认）。"""
    from crud.vat_business_info import upsert_business_info as _upsert
    from enums import (
        VAT_INFO_BUSINESS_TYPE_VALUES, VAT_INFO_CONSOLIDATION_VALUES,
        VAT_INFO_DECLARATION_TYPE_VALUES, VAT_INFO_FILING_FREQUENCY_VALUES,
        VAT_INFO_FILING_ITEM_VALUES, VAT_INFO_POLICY_TYPE_VALUES,
        VAT_INFO_SPECIAL_TAXPAYER_VALUES,
    )

    # 枚举校验：取值必须来自 enums.py（G-33/G-34：不散写、不手拼清单）
    scalar_rules = {
        "filing_item": VAT_INFO_FILING_ITEM_VALUES,
        "filing_frequency": VAT_INFO_FILING_FREQUENCY_VALUES,
        "declaration_type": VAT_INFO_DECLARATION_TYPE_VALUES,
        "consolidation": VAT_INFO_CONSOLIDATION_VALUES,
    }
    for field, allowed in scalar_rules.items():
        value = body.get(field)
        if value is not None and value not in allowed:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 取值非法：{value!r}；"
                           f"合法值：{legal_values_text(allowed)}"})

    list_rules = {
        "business_types": VAT_INFO_BUSINESS_TYPE_VALUES,
        "special_taxpayer_types": VAT_INFO_SPECIAL_TAXPAYER_VALUES,
        "policy_types": VAT_INFO_POLICY_TYPE_VALUES,
    }
    for field, allowed in list_rules.items():
        value = body.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 必须是数组"})
        illegal = [v for v in value if v not in allowed]
        if illegal:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": f"{field} 含非法取值：{illegal}；"
                           f"合法值：{legal_values_text(allowed)}"})

    payload = {k: v for k, v in body.items() if k in _VAT_INFO_FIELDS}
    if "taxpayer_qualification" in body:
        payload["taxpayer_qualification"] = body["taxpayer_qualification"]
        payload["taxpayer_qualification_source"] = "manual"
    if "taxpayer_qualification_effective_from" in body:
        raw = body["taxpayer_qualification_effective_from"]
        payload["taxpayer_qualification_effective_from"] = (
            date.fromisoformat(raw) if raw else None)

    record = _upsert(db, account_id, period, payload)
    log_op(db, account_id, "upsert", "vat_business_info", record.id,
           f"业务信息表录入: 属期={period}", operator=operator)
    db.commit()
    return {"ok": True, "data": _business_info_payload(record)}


@router.get("/business-info/derive-qualification", response_model=dict)
def derive_qualification(
    period: str = Query(..., description="税款所属期，如 2027-Q1"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """从身份历史按属期推导纳税人资格，标明来源。

    查不到就返回 None——不拿当前快照顶替（§2.9 禁止跨来源兜底）。
    """
    from crud.vat_business_info import derive_taxpayer_qualification
    from utils.period import parse_period_bounds
    start, _ = parse_period_bounds(period)
    derived = derive_taxpayer_qualification(db, account_id, start)
    if derived is None:
        return {
            "ok": True,
            "data": None,
            "note": "身份历史里查不到该属期的纳税人资格，不猜测；请人工确认",
        }
    return {"ok": True, "data": derived}
