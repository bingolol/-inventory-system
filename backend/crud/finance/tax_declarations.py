"""税务申报：增值税/企业所得税/资产折旧明细"""

import re
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc

import models
from enums import (InvoiceDirection, InvoiceType,
                   CertificationStatus, TaxpayerType)
from services.taxpayer_history import identity_segments, resolve_identity_record
from utils import _d, Q2
from utils.period import month_period_to_quarter, period_bounds, period_end_date, quarter_bounds
from errors import BusinessError, ErrorCode
from accounting_engine import AccountingEngine
from policy.entity_profile import load_account_with_profile, load_profile
from policy.policy_engine import calculate_vat as policy_vat, calculate_income_tax as policy_income_tax
from policy.vat_facts import resolve_small_scale_vat_policy, validate_small_scale_invoice_rate
from models_finance import (
    Ledger, LedgerAccount, AccountMove, AccountMoveLine,
    VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration,
)
from lineage import reads, TIER_L1, TIER_L2, TIER_L3, TIER_L4

_engine = AccountingEngine()

_VAT_PERIOD_PATTERN = re.compile(r"^\d{4}-(Q[1-4]|0[1-9]|1[0-2])$")
_VAT_IDENTITY_TYPES = ("small_scale", "general")

# 小规模销项发票的可用税率由政策层按所属期给出；CRUD 只调用校验，不内置税率表。


def _quarter_range(year: int, quarter: int):
    return quarter_bounds(year, quarter)


def _vat_calendar_window(period: str) -> dict:
    """属期格式只决定日历范围；类型和可申报区间由身份历史决定。"""
    if not isinstance(period, str) or not _VAT_PERIOD_PATTERN.match(period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "申报属期必须为 YYYY-Qn 或 YYYY-MM，如 2026-Q2 / 2026-06"},
        )
    if "-Q" in period:
        start, end_exclusive = quarter_bounds(int(period[:4]), int(period[-1]))
        return {
            "is_quarter": True,
            "start": start.date(),
            "end_exclusive": end_exclusive.date(),
        }
    start, end = period_bounds(period)
    return {
        "is_quarter": False,
        "start": start,
        "end_exclusive": end + timedelta(days=1),
    }


def resolve_vat_period(db: Session, account_id: int, period: str,
                       taxpayer_type: str | None = None) -> dict:
    """按确认的身份边界解析 VAT 属期类型与区间。

    季度对应小规模、月度对应一般纳税人；格式只是申报节奏，若身份历史里
    没有该节奏对应的身份，抛 VAT_PERIOD_TYPE_MISMATCH，而不是按格式猜类型。
    """
    window = _vat_calendar_window(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    segments = identity_segments(db, account, window["start"], window["end_exclusive"])
    cadence_type = "small_scale" if window["is_quarter"] else "general"
    present_types = {segment[2] for segment in segments}
    if taxpayer_type:
        if taxpayer_type not in _VAT_IDENTITY_TYPES:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "纳税人类型必须是 small_scale 或 general"})
        if taxpayer_type != cadence_type or taxpayer_type not in present_types:
            raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
                "period": period, "taxpayer_type": taxpayer_type})
    else:
        taxpayer_type = cadence_type
        if taxpayer_type not in present_types:
            raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
                "period": period,
                "taxpayer_type": "general" if cadence_type == "small_scale" else "small_scale",
            })
    matching = [index for index, segment in enumerate(segments)
                if segment[2] == taxpayer_type]
    if matching != list(range(matching[0], matching[-1] + 1)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
            f"属期 {period} 内身份多次切换，无法用一个申报区间覆盖；请核对身份历史")})
    range_start = segments[matching[0]][0]
    range_end_exclusive = segments[matching[-1]][1]
    return {
        "period": period,
        "taxpayer_type": taxpayer_type,
        "is_quarter": window["is_quarter"],
        "period_start": range_start,
        "period_end": range_end_exclusive - timedelta(days=1),
        "start_at": datetime.combine(range_start, datetime.min.time()),
        "end_at": datetime.combine(range_end_exclusive, datetime.min.time()),
    }


def declaration_legacy_period(db: Session, account_id: int, declaration) -> bool | None:
    """已保存快照是否仍符合当前确认边界；身份不明时返回 None，不改快照。"""
    try:
        resolved = resolve_vat_period(
            db, account_id, declaration.period, taxpayer_type=declaration.taxpayer_type)
    except BusinessError as error:
        if error.code in (ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED,
                          ErrorCode.ACCOUNT_NOT_FOUND):
            return None
        return True
    return (declaration.period_start != resolved["period_start"]
            or declaration.period_end != resolved["period_end"]
            or declaration.taxpayer_type != resolved["taxpayer_type"])


def compute_carry_forward(db, account, start_date, profile=None):
    """计算一般纳税人上期期末留抵税额。小规模纳税人返回 0。"""
    if not account:
        return Decimal("0")
    # 留抵属于一般纳税人属期：优先复用调用方已有的所属期画像。
    if profile is None:
        profile = load_profile(db, account.id, ref_date=start_date.date())
    if profile.vat_type != "general":
        return Decimal("0")
    prev_end = start_date - timedelta(seconds=1)
    ledger = db.query(Ledger).filter(Ledger.code == account.code).first()
    if not ledger:
        return Decimal("0")
    def _deb(code, cutoff):
        r = db.query(sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.debit_l2), 0)).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == code,
            AccountMove.date_l1 <= cutoff).scalar()
        return _d(r)
    def _crd(code, cutoff):
        r = db.query(sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.credit_l2), 0)).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == code,
            AccountMove.date_l1 <= cutoff).scalar()
        return _d(r)
    prev_input = _deb("222102", prev_end) - _crd("222102", prev_end)
    prev_output = _crd("222101", prev_end) - _deb("222101", prev_end)
    return max(prev_input - prev_output, Decimal("0")).quantize(Q2)


def compute_vat_prepaid(db, account_id, year, quarter):
    """汇总同年此前季度已预缴增值税（vat_transfer_out 累计）。"""
    _, prev_q_end_exclusive = _quarter_range(year, quarter)
    prev_q_end = prev_q_end_exclusive - timedelta(days=1)
    year_start = datetime(year, 1, 1)
    import models
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        return Decimal("0")
    ledger = db.query(Ledger).filter(Ledger.code == account.code).first()
    if not ledger:
        return Decimal("0")
    total = _d(db.query(sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.credit_l2), 0)).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id
    ).filter(
        AccountMove.ledger_id == ledger.id,
        AccountMove.source_model == "vat_transfer_out",
        AccountMove.date_l1 >= year_start,
        AccountMove.date_l1 <= prev_q_end,
    ).scalar())
    return total.quantize(Q2)


_SEGMENT_SUM_KEYS = (
    "output_total", "ordinary_revenue", "ordinary_tax_l1", "special_revenue",
    "special_revenue_1pct", "special_revenue_3pct", "special_tax_1pct",
    "special_tax_3pct", "output_tax_l1", "input_total", "input_tax_l1",
)


def _aggregate_identity(db: Session, account_id: int, start_date: datetime,
                        end_date_exclusive: datetime, account, profile) -> dict:
    """单一身份区间内的发票汇总；调用方保证区间不跨身份边界。"""
    if account is None or profile is None:
        account, profile = load_account_with_profile(
            db, account_id, ref_date=start_date.date())
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    out_invoices = db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.direction == InvoiceDirection.OUT,
        models.Invoice.issue_date_l1 >= start_date,
        models.Invoice.issue_date_l1 < end_date_exclusive,
    ).all()

    output_total = Decimal('0')
    ordinary_revenue = Decimal('0')
    ordinary_tax_l1 = Decimal('0')
    special_revenue = Decimal('0')
    special_revenue_1pct = Decimal('0')
    special_revenue_3pct = Decimal('0')
    special_tax_1pct = Decimal('0')
    special_tax_3pct = Decimal('0')
    output_tax_l1 = Decimal('0')
    # 画像取所属期身份（上方 load_account_with_profile 已按 ref_date 解析历史身份），
    # 防止主体类型变更后回溯属期误用当前身份。
    is_small_scale = profile.vat_type != TaxpayerType.GENERAL
    vat_policy = resolve_small_scale_vat_policy(start_date.date()) if is_small_scale else None
    for inv in out_invoices:
        rev = _d(inv.amount_without_tax_l1)
        tax = _d(inv.tax_amount_l1)
        rate = _d(inv.tax_rate_l1)
        output_total += rev
        output_tax_l1 += tax
        # 按发票类型 + 税率拆分：小规模普票可享受免税，专票按交易选择 1%/3%。
        # 国家税务总局公告2026年第4号把放弃免税/减税绑定在“开具专票”上，
        # 因此 invoice_type=special + 票面 tax_rate_l1 已能表达，无需新增可空字段。
        if inv.invoice_type == InvoiceType.SPECIAL:
            if is_small_scale:
                validate_small_scale_invoice_rate(vat_policy, inv.invoice_type, rate, inv.invoice_no)
                if rate == vat_policy.reduced_rate:
                    special_revenue_1pct += rev
                    special_tax_1pct += tax
                elif rate == vat_policy.standard_rate:
                    special_revenue_3pct += rev
                    special_tax_3pct += tax
            special_revenue += rev
        else:
            if is_small_scale:
                validate_small_scale_invoice_rate(vat_policy, inv.invoice_type, rate, inv.invoice_no)
            ordinary_revenue += rev
            ordinary_tax_l1 += tax

    input_total = Decimal('0')
    input_tax_l1 = Decimal('0')
    in_invoices = []
    if profile.vat_type == TaxpayerType.GENERAL:
        in_invoices = db.query(models.Invoice).filter(
            models.Invoice.account_id == account_id,
            models.Invoice.direction == InvoiceDirection.IN,
            models.Invoice.issue_date_l1 >= start_date,
            models.Invoice.issue_date_l1 < end_date_exclusive,
        ).all()
        for inv in in_invoices:
            # 进项抵扣：仅已认证的增值税专用发票
            if inv.invoice_type == InvoiceType.SPECIAL and inv.certification_status_l3 == CertificationStatus.CERTIFIED:
                input_total += _d(inv.amount_without_tax_l1)
                input_tax_l1 += _d(inv.tax_amount_l1)

    return {
        "account": account,
        "profile": profile,
        "out_invoices": out_invoices,
        "in_invoices": in_invoices,
        "output_total": output_total,
        "ordinary_revenue": ordinary_revenue,
        "ordinary_tax_l1": ordinary_tax_l1,
        "special_revenue": special_revenue,
        "special_revenue_1pct": special_revenue_1pct,
        "special_revenue_3pct": special_revenue_3pct,
        "special_tax_1pct": special_tax_1pct,
        "special_tax_3pct": special_tax_3pct,
        "output_tax_l1": output_tax_l1,
        "input_total": input_total,
        "input_tax_l1": input_tax_l1,
    }


def _merge_identity_aggregates(account, results: list) -> dict:
    merged = {
        "account": account,
        "profile": results[-1]["profile"],
        "out_invoices": [],
        "in_invoices": [],
    }
    for key in _SEGMENT_SUM_KEYS:
        merged[key] = sum((item[key] for item in results), Decimal("0"))
    for item in results:
        merged["out_invoices"].extend(item["out_invoices"])
        merged["in_invoices"].extend(item["in_invoices"])
    return merged


@reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
@reads("Invoice.certification_status_l3", tier=TIER_L3, source="policy")
@reads("Invoice.amount_without_tax_l1", tier=TIER_L1, source="external")
@reads("Invoice.tax_amount_l1", tier=TIER_L1, source="external")
def aggregate_vat_invoices(db: Session, account_id: int, start_date: datetime, end_date_exclusive: datetime,
                           account=None, profile=None):
    """汇总一个增值税属期内的发票数据（销项 + 进项抵扣）—— 单一真相源。

    被 routers/tax.py（报表页）与 generate_vat_declaration（申报表）、
    engine_tax_check（税务核对）共用，避免双轨计算导致一般纳税人进项抵扣
    在某一路径遗漏（历史 bug：generate_vat_declaration 未传 input_tax_l1，
    造成一般纳税人应纳税额虚高、附加税虚高，并经 generate_income_tax_prepayment 传播至所得税）。

    日期边界：左闭右开 [start_date, end_date_exclusive)。
    进项抵扣规则：仅一般纳税人，且仅已认证的增值税专用发票可抵扣。

    不传 profile 时按 identity_segments 切窗，逐段用各自身份汇总后相加；
    返回的 segments 供调用方按段计算税额，profile 为期间末身份。
    显式传 profile 表示调用方已确认整段属同一身份，不做切分。

    架构约束（project_memory）：只允许开票订单录入，不存在无票收入兜底。
    所有提交给税务局的报表必须且仅从发票表取数。
    """
    if profile is not None:
        if account is None:
            account, profile = load_account_with_profile(
                db, account_id, ref_date=start_date.date())
        result = _aggregate_identity(
            db, account_id, start_date, end_date_exclusive, account, profile)
        result["segments"] = [{
            "start": start_date,
            "end_exclusive": end_date_exclusive,
            "taxpayer_type": profile.vat_type,
            "profile": profile,
            **{key: result[key] for key in _SEGMENT_SUM_KEYS},
        }]
        return result

    if account is None:
        account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    identity_rows = identity_segments(
        db, account, start_date.date(), end_date_exclusive.date())
    if not identity_rows:
        _, profile = load_account_with_profile(
            db, account_id, ref_date=start_date.date())
        result = _aggregate_identity(
            db, account_id, start_date, end_date_exclusive, account, profile)
        result["segments"] = [{
            "start": start_date,
            "end_exclusive": end_date_exclusive,
            "taxpayer_type": profile.vat_type,
            "profile": profile,
            **{key: result[key] for key in _SEGMENT_SUM_KEYS},
        }]
        return result

    results = []
    for segment_start, segment_end, taxpayer_type, _record in identity_rows:
        segment_dt_start = datetime.combine(segment_start, datetime.min.time())
        segment_dt_end = datetime.combine(segment_end, datetime.min.time())
        segment_account, segment_profile = load_account_with_profile(
            db, account_id, ref_date=segment_start)
        result = _aggregate_identity(
            db, account_id, segment_dt_start, segment_dt_end,
            segment_account, segment_profile)
        results.append((result, segment_dt_start, segment_dt_end,
                        taxpayer_type, segment_profile))

    if len(results) == 1:
        merged = results[0][0]
    else:
        merged = _merge_identity_aggregates(account, [item[0] for item in results])
    merged["segments"] = [{
        "start": result[1],
        "end_exclusive": result[2],
        "taxpayer_type": result[3],
        "profile": result[4],
        **{key: result[0][key] for key in _SEGMENT_SUM_KEYS},
    } for result in results]
    return merged


def _quarter_period(year: int, quarter: int) -> str:
    return f"{year}-Q{quarter}"


def resolve_declaration_periods(db: Session, account_id: int, period: str):
    """把 YYYY-MM 核对月解析成三张申报快照各自使用的属期。

    核对月按月末身份归类：月中切换后，切换后的月度申报属于该月。
    增值税/附加税：一般纳税人按月（YYYY-MM），小规模按季（YYYY-Qn）；
    企业所得税预缴始终按季（YYYY-Qn）。
    """
    quarter_period = month_period_to_quarter(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    identity = resolve_identity_record(db, account, period_end_date(period))
    vat_period = period if identity["taxpayer_type_l3"] == TaxpayerType.GENERAL else quarter_period
    return vat_period, quarter_period


def load_declared_values(db: Session, account_id: int, period: str) -> dict:
    """按核对月自动装载三张申报快照中的外部申报值。

    只返回确实存在的申报项；缺失的键交给 TaxCheckEngine 记为 no_data，
    不能用 0 猜测未申报。
    """
    vat_period, income_period = resolve_declaration_periods(db, account_id, period)
    declared = {}

    vat = db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == vat_period,
    ).first()
    if vat:
        declared["sales"] = _d(vat.total_revenue_l1)
        declared["output_vat"] = _d(vat.output_tax_l1)
        declared["input_vat"] = _d(vat.input_tax_l1)
        declared["unpaid_vat"] = _d(vat.vat_payable_l1)
        declared["vat_payable_l1"] = _d(vat.vat_payable_l1)

    surcharge = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period == vat_period,
    ).first()
    if surcharge:
        declared["surcharge"] = _d(surcharge.total_l1)

    income = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
        IncomeTaxDeclaration.period == income_period,
    ).first()
    if income:
        declared["income_tax"] = _d(income.actual_tax_payable_l1)
        declared["gross_profit"] = _d(income.actual_profit_l1)

    return declared


def declared_amount_for(db: Session, account_id: int, tax_type: str, period: str):
    """返回 (申报快照 ID, 应缴金额)；未申报返回 (None, None)。"""
    if tax_type == "vat":
        row = db.query(VATDeclaration).filter(
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        return (row.id, _d(row.vat_payable_l1)) if row else (None, None)
    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == period,
        ).first()
        return (row.id, _d(row.total_l1)) if row else (None, None)
    if tax_type == "income_tax":
        row = db.query(IncomeTaxDeclaration).filter(
            IncomeTaxDeclaration.account_id == account_id,
            IncomeTaxDeclaration.period == period,
        ).first()
        return (row.id, _d(row.tax_supplement_l1)) if row else (None, None)
    return None, None


def tax_paid_amount(db: Session, account_id: int, tax_type: str, period: str) -> Decimal:
    """归属到某税种/属期的实际缴款净额（红冲负数为反向记录）。"""
    total = db.query(sqlfunc.coalesce(sqlfunc.sum(models.Payment.amount_l1), 0)).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == "tax",
        models.Payment.tax_type == tax_type,
        models.Payment.tax_period == period,
    ).scalar()
    return _d(total).quantize(Q2)


def _tax_debit_lines(db: Session, account_id: int, tax_type: str, period: str,
                     declared: Decimal) -> list[dict]:
    """返回缴款将生成的借方行；与缴款校验共用 services.tax_payment_lines。"""
    from services.tax_payment_lines import derive_tax_debit_lines

    if tax_type == "vat":
        vat = db.query(VATDeclaration).filter(
            VATDeclaration.account_id == account_id,
            VATDeclaration.period == period,
        ).first()
        vat_type = vat.taxpayer_type if vat else load_profile(db, account_id).vat_type
        return derive_tax_debit_lines("vat", declared, vat_type=vat_type)
    if tax_type == "surcharge":
        row = db.query(SurchargeDeclaration).filter(
            SurchargeDeclaration.account_id == account_id,
            SurchargeDeclaration.period == period,
        ).first()
        if not row:
            return []
        components = [
            ("222110", row.urban_construction_tax_l1),
            ("222111", row.education_surcharge_l1),
            ("222112", row.local_education_surcharge_l1),
        ]
        return derive_tax_debit_lines(
            "surcharge", declared, surcharge_components=components)
    if tax_type == "income_tax":
        return derive_tax_debit_lines("income_tax", declared)
    return []


def derive_tax_status(db: Session, account_id: int, tax_type: str, period: str) -> dict:
    """申报状态由「快照 + 归属缴款」派生，不建状态表。"""
    snapshot_id, declared = declared_amount_for(db, account_id, tax_type, period)
    paid = tax_paid_amount(db, account_id, tax_type, period)
    if snapshot_id is None:
        status = "未申报"
        remaining = None
    else:
        paid_net = max(paid, Decimal("0"))
        remaining = (declared - paid_net).quantize(Q2)
        if remaining <= 0:
            status = "已缴清"
        else:
            status = "已申报未缴"

    unattributed = db.query(
        sqlfunc.count(models.Payment.id),
        sqlfunc.coalesce(sqlfunc.sum(models.Payment.amount_l1), 0),
    ).filter(
        models.Payment.account_id == account_id,
        models.Payment.payment_type == "tax",
        models.Payment.tax_type.is_(None),
    ).one()

    return {
        "tax_type": tax_type,
        "period": period,
        "status": status,
        "declared_amount": declared,
        "paid_amount": paid,
        "remaining_amount": remaining,
        "snapshot_id": snapshot_id,
        "debit_lines": (
            _tax_debit_lines(db, account_id, tax_type, period, declared)
            if snapshot_id is not None and declared is not None else []
        ),
        "unattributed_payment_count": int(unattributed[0] or 0),
        "unattributed_payment_amount": _d(unattributed[1]).quantize(Q2),
    }


@reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
@reads("Invoice.amount_without_tax_l1", tier=TIER_L1, source="external")
@reads("Invoice.tax_amount_l1", tier=TIER_L1, source="external")
def generate_vat_declaration(db: Session, account_id: int, year: int, quarter: int):
    """生成增值税纳税申报表"""
    start_date, end_date_exclusive = _quarter_range(year, quarter)

    agg = aggregate_vat_invoices(db, account_id, start_date, end_date_exclusive)
    if len(agg["segments"]) > 1:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
            f"{year}-Q{quarter} 内身份多次变化，不能生成单一增值税申报表；"
            "请按身份段分别申报")})
    account = agg["account"]
    # 申报表复用发票汇总的所属期画像，避免同一请求重复查询。
    profile = agg["profile"]
    carry_forward_l1 = compute_carry_forward(db, account, start_date, profile)
    vat_result = policy_vat(
        profile=profile,
        total_revenue_l1=agg["output_total"],
        input_tax_l1=agg["input_tax_l1"],
        output_tax_l1=agg["output_tax_l1"],
        ordinary_revenue=agg["ordinary_revenue"],
        special_revenue_1pct=agg["special_revenue_1pct"],
        special_revenue_3pct=agg["special_revenue_3pct"],
        carry_forward_l1=carry_forward_l1,
        ref_date=start_date.date(),
    )

    # 已预缴税额（从之前的季度申报）
    tax_paid = compute_vat_prepaid(db, account_id, year, quarter)

    # 应补退税额
    tax_supplement = vat_result.tax_payable - tax_paid

    return {
        "year": year,
        "quarter": quarter,
        "period_start": start_date.strftime("%Y-%m-%d"),
        "period_end": (end_date_exclusive - timedelta(days=1)).strftime("%Y-%m-%d"),
        "total_revenue_l1": vat_result.total_revenue_l1.quantize(Q2),
        "output_tax_l1": agg["output_tax_l1"].quantize(Q2),
        "input_tax_l1": agg["input_tax_l1"].quantize(Q2),
        "carry_forward_l1": carry_forward_l1.quantize(Q2),
        "tax_rate": vat_result.tax_rate,
        "tax_payable_gross": vat_result.tax_payable_gross,
        "tax_reduction": vat_result.tax_reduction,
        "tax_payable": vat_result.tax_payable,
        "tax_paid": tax_paid.quantize(Q2),
        "tax_supplement": tax_supplement.quantize(Q2),
        "reduction_item": vat_result.reduction_item,
        "reduction_amount": vat_result.reduction_amount,
        "policy_period": vat_result.policy_period,
        "threshold_amount": vat_result.threshold_amount,
        "threshold_inclusive": vat_result.threshold_inclusive,
        "is_at_or_above_threshold": vat_result.is_at_or_above_threshold,
        "ordinary_tax": vat_result.ordinary_tax,
        "special_tax_1pct": vat_result.special_tax_1pct,
        "special_tax_3pct": vat_result.special_tax_3pct,
        "invoice_list": agg["out_invoices"],
    }


# ── 企业所得税预缴申报表 (A类) ──

@reads("Invoice.amount_without_tax_l1", tier=TIER_L1, source="external")
@reads("Account.taxpayer_type_l3", tier=TIER_L3, source="policy")
@reads("IncomeTaxDeclaration.declared_prepaid_cumulative_l1", tier=TIER_L1, source="external")
@reads("IncomeTaxDeclaration.tax_supplement_l1", tier=TIER_L1, source="external")
@reads("SaleItem.quantity_l1", tier=TIER_L1, source="external")
@reads("SaleItem.unit_cost_l2", tier=TIER_L2, source="engine")
@reads("Expense.amount_l1", tier=TIER_L1, source="external")
def generate_income_tax_prepayment(db: Session, account_id: int, year: int, quarter: int):
    """生成企业所得税预缴申报表（会计准则口径）"""
    # 确定季度日期范围（左闭右开，与 VAT 申报一致）
    start_date, end_date_exclusive = _quarter_range(year, quarter)
    end_date_str = (end_date_exclusive - timedelta(days=1)).strftime("%Y-%m-%d")

    # 会计准则口径：直接复用利润表，与 /api/income-tax-report 一致。
    from .income_statement import generate_income_statement
    is_data = generate_income_statement(
        db, account_id,
        start_date.strftime("%Y-%m-%d"),
        end_date_str
    )

    operating_revenue = _d(is_data.get("revenue", 0))
    operating_cost = _d(is_data.get("cost_of_goods_sold", 0))
    tax_and_surcharge = _d(is_data.get("tax_surcharges", 0))
    operating_expenses = _d(is_data.get("total_operating_expenses", 0)) - tax_and_surcharge
    gross_profit = _d(is_data.get("gross_profit_total", 0))  # 利润总额

    # 实际利润额（简化，不考虑纳税调整）
    actual_profit = gross_profit

    # 使用 policy_engine 计算企业所得税
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    profile = load_profile(db, account_id, ref_date=start_date.date()) if account else None
    if profile is None:
        from policy.entity_profile import EntityProfile
        profile = EntityProfile(vat_type="small_scale", income_type="small_micro", surcharge_halved_l3=True, effective_date=start_date.date())
    tax_result = policy_income_tax(
        profile=profile,
        profit=actual_profit,
        ref_date=start_date.date(),
    )

    # 已预缴所得税额：按此前各期的实际申报事实推定（A200000 第30行口径），
    # 不得用账面 tax_income 计提数代替实际预缴（Issue #28 审核修正）。
    prepaid_tax = Decimal('0')
    prior_decls = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
        IncomeTaxDeclaration.period >= f"{year}-Q1",
        IncomeTaxDeclaration.period < f"{year}-Q{quarter}",
    ).order_by(IncomeTaxDeclaration.period).all()
    if prior_decls:
        latest = prior_decls[-1]
        prepaid_tax = (_d(latest.declared_prepaid_cumulative_l1)
                       + _d(latest.tax_supplement_l1)).quantize(Q2)

    # 本期应补退所得税额
    tax_supplement = (tax_result.actual_tax - prepaid_tax).quantize(Q2)

    return {
        "period": _quarter_period(year, quarter),
        "year": year,
        "quarter": quarter,
        "period_start": start_date.strftime("%Y-%m-%d"),
        "period_end": end_date_str,
        "operating_revenue": operating_revenue.quantize(Q2),
        "operating_cost": operating_cost.quantize(Q2),
        "tax_and_surcharge": tax_and_surcharge.quantize(Q2),
        "operating_expenses": operating_expenses.quantize(Q2),
        "gross_profit": gross_profit.quantize(Q2),
        "special_business_income": Decimal('0').quantize(Q2),
        "tax_exempt_income": Decimal('0').quantize(Q2),
        "tax_deduction_income": Decimal('0').quantize(Q2),
        "additional_deduction": Decimal('0').quantize(Q2),
        "tax_reduction_income": Decimal('0').quantize(Q2),
        "actual_profit": tax_result.profit.quantize(Q2),
        "tax_rate": tax_result.tax_rate,
        "tax_payable": tax_result.tax_payable.quantize(Q2),
        "small_micro_discount": tax_result.reduction_amount.quantize(Q2),
        "actual_tax_payable": tax_result.actual_tax.quantize(Q2),
        "special_business_prepaid": Decimal('0').quantize(Q2),
        "prepaid_tax": prepaid_tax.quantize(Q2),
        "tax_supplement": tax_supplement,
    }


# ── 资产加速折旧明细表 (A201020) ──

@reads("FixedAsset.salvage_rate_l3", tier=TIER_L3, source="policy")
@reads("FixedAsset.useful_life_l3", tier=TIER_L3, source="policy")
@reads("FixedAsset.depreciation_method_l3", tier=TIER_L3, source="policy")
@reads("FixedAsset.original_value_l1", tier=TIER_L1, source="external")
@reads("FixedAssetDepreciation.accumulated_after_l2", tier=TIER_L2, source="engine")
def generate_asset_depreciation_detail(db: Session, account_id: int, year: int, quarter: int):
    """生成资产加速折旧明细表"""
    # 确定季度日期范围（统一用 _quarter_range 左闭右开，与其他税务函数一致）
    start_date, end_date_exclusive = _quarter_range(year, quarter)
    end_date = end_date_exclusive - timedelta(days=1)

    # 固定资产明细
    assets = []
    total_original_value = Decimal('0')
    total_depreciation = Decimal('0')
    total_accumulated = Decimal('0')

    fixed_assets = db.query(models.FixedAsset).filter(
        models.FixedAsset.account_id == account_id,
        models.FixedAsset.status == "在用"
    ).all()

    for asset in fixed_assets:
        if asset.start_date_l1 and asset.start_date_l1 <= end_date.date():
            # 计算本期折旧（使用 AccountingEngine）
            months = (end_date.year - asset.start_date_l1.year) * 12 + (end_date.month - asset.start_date_l1.month)
            if 0 < months <= asset.useful_life_l3:
                result = _engine.calculate_depreciation_straight_line(
                    original_value=_d(asset.original_value_l1),
                    salvage_rate=_d(asset.salvage_rate_l3),
                    useful_life=asset.useful_life_l3,
                    months_used=months
                )
                period_depreciation = result.monthly_depreciation
                accumulated = result.accumulated_depreciation
            else:
                period_depreciation = Decimal('0')
                last_dep = db.query(sqlfunc.max(models.FixedAssetDepreciation.accumulated_after_l2)).filter(
                    models.FixedAssetDepreciation.asset_id == asset.id,
                    models.FixedAssetDepreciation.account_id == account_id
                ).scalar()
                accumulated = _d(last_dep) if last_dep else Decimal('0')

            assets.append({
                "name": asset.name,
                "category": asset.category or "固定资产",
                "original_value": _d(asset.original_value_l1).quantize(Q2),
                "depreciation_method": asset.depreciation_method_l3,
                "useful_life": asset.useful_life_l3,
                "period_depreciation": period_depreciation.quantize(Q2),
                "accumulated_depreciation": accumulated.quantize(Q2)
            })

            total_original_value += _d(asset.original_value_l1)
            total_depreciation += period_depreciation
            total_accumulated += accumulated

    return {
        "year": year,
        "quarter": quarter,
        "account_id": account_id,
        "assets": assets,
        "total_original_value": total_original_value.quantize(Q2),
        "total_depreciation": total_depreciation.quantize(Q2),
        "total_accumulated": total_accumulated.quantize(Q2)
    }


# ── 声明快照存取（VATDeclaration / SurchargeDeclaration）──
# 由 routers/tax_declaration.py 下沉。全部为只读查询，强制 account_id 过滤。

def get_vat_declaration(db: Session, account_id: int, period: str):
    """按账本 + 属期取 VAT 声明快照，无则返回 None"""
    return db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == period,
    ).first()


def get_surcharge_declaration(db: Session, account_id: int, period: str):
    """按账本 + 属期取附加税声明，无则返回 None"""
    return db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period == period,
    ).first()


def list_vat_declarations(db: Session, account_id: int):
    """按 id 倒序列出账本内全部 VAT 声明"""
    return db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
    ).order_by(VATDeclaration.id.desc()).all()


def declarations_by_period(db: Session, account_id: int, periods: list) -> dict:
    """批量查询一组属期的声明状态，返回 {period: (vat_decl, sur_decl)}。

    替代循环内逐条 first() 的 N+1 查询（pending-declarations /
    declarations 列表场景）。属期在账本内唯一，每组取最早一条，
    与单条查询语义一致。
    """
    result = {p: (None, None) for p in periods}
    if not periods:
        return result
    for v in db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period.in_(periods),
    ).order_by(VATDeclaration.id).all():
        if result[v.period][0] is None:
            result[v.period] = (v, result[v.period][1])
    for s in db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period.in_(periods),
    ).order_by(SurchargeDeclaration.id).all():
        if result[s.period][1] is None:
            result[s.period] = (result[s.period][0], s)
    return result
