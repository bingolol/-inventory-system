"""税务声明 Command — 增值税/附加税申报声明的命令

VATDeclaration: 用户提交时锁定 VAT 快照（L1 外部输入）
SurchargeDeclaration: 用户录入实际附加税（L1 外部输入），录入即过账 + 级联修正
"""
import logging
import re
from utils.dataclass_compat import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
from models_finance import (
    IncomeTaxDeclaration, OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL,
    SurchargeDeclaration, VATDeclaration,
)
from finance_integration import post_journal, get_or_create_ledger_id
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from utils import _d, Q2
from utils.price import TAX_RATE_QUANT, ROUND_HALF_UP
from utils.period import quarter_bounds
from policy.entity_profile import build_profile
from services.taxpayer_history import resolve_identity_for_period_by_account

logger = logging.getLogger("inventory")
from utils.period import period_hash
from account_codes import TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_LOCAL_EDUCATION
from operation_result import EntityType


def _as_datetime(value):
    """输入契约为日期；库里时间列按北京时间零点存，回显保持时间戳格式。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return value


# ── 覆盖前报差异（VAT / 所得税共用） ──
#
# 同一属期重复申报不是单纯的「已存在」：覆盖会删掉旧快照、按新口径重建，
# 旧值从此不可见。因此拒绝时要把「旧值 → 本次会写入的值」逐项交回调用方，
# 由调用方报给用户、用户确认后才允许带 force=True 重提。

def _q2_or_none(value) -> Optional[Decimal]:
    """差异对比用的金额归一：None 保持 None，不折 0（缺值不等于零）。"""
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _build_override_changes(pairs) -> list:
    """逐项对比旧申报与本次提交，只列真正变化的字段。

    一侧缺值时 delta 记 None：从「未录入」变成数字本身是变化，但差额无从计算，
    不能用 0 或新值冒充差额（差额可解释原则）。
    """
    changes = []
    for field, label, old_value, new_value in pairs:
        old_q2 = _q2_or_none(old_value)
        new_q2 = _q2_or_none(new_value)
        if old_q2 == new_q2:
            continue
        changes.append({
            "field": field,
            "label": label,
            "old": None if old_q2 is None else float(old_q2),
            "new": None if new_q2 is None else float(new_q2),
            "delta": (None if old_q2 is None or new_q2 is None
                      else float(new_q2 - old_q2)),
        })
    return changes


def _override_payload(period: str, tax_type_label: str, declaration_id: int,
                      existing: dict, incoming: dict, changes: list,
                      side_effects: list) -> dict:
    """覆盖确认的错误载荷：属期 + 旧快照标识 + 新旧值 + 逐项差异 + 副作用。

    副作用单列，是因为覆盖不只改数字：增值税会先冲红该属期的转出未交增值税
    凭证再重建，用户确认前必须知道这一点。
    """
    return {
        "period": period,
        "tax_type_label": tax_type_label,
        "declaration_id": declaration_id,
        "existing": {field: None if value is None else float(value)
                     for field, value in existing.items()},
        "incoming": {field: None if value is None else float(value)
                     for field, value in incoming.items()},
        "changes": changes,
        "side_effects": side_effects,
    }


# ── VAT 声明 ──

@dataclass
class DeclareVAT(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    taxpayer_type: str = ""
    # 申报事实（双轨）：实际申报数是缴款基准开关；计算值一律保留为建议值不覆盖
    declared_vat_l1: Optional[Decimal] = None
    declared_at: Optional[datetime] = None
    source_evidence: str = ""
    # force=True 覆盖已存在的声明：删除前冲红 vat_transfer_out 凭证，避免 dangling
    # AccountMove 导致 BS 不平。冲红属写原语，只在命令层调用，路由不得直调。
    force: bool = False


# 覆盖差异的比对列：申报快照里业务看得懂的六个金额，属期与身份本身不算金额差异
_VAT_OVERRIDE_FIELDS = {
    "total_revenue_l1": "销售额合计",
    "output_tax_l1": "销项税额",
    "input_tax_l1": "进项税额",
    "carry_forward_l1": "上期留抵税额",
    "vat_payable_l1": "建议应纳增值税",
    "declared_vat_l1": "实际申报增值税",
}

_VAT_OVERRIDE_SIDE_EFFECTS = (
    "删除该属期的旧申报快照及其申报证据（来源证据、申报日期一并丢失）",
    "冲红该属期已生成的转出未交增值税凭证（vat_transfer_out）",
    "按本次口径重新生成申报快照与转出未交增值税凭证",
)


def compute_vat_declaration_facts(db: Any, account_id: int, period: str,
                                  resolved: dict) -> dict:
    """按属期发票汇总与政策口径算出本次申报要落库的快照值（只算不写）。

    正式申报、覆盖前报差异、dry_run 预览三处共用：申报快照那几个金额列只有
    这一个来源，口径变动不会只在某一条路径上生效。
    """
    from crud.finance import aggregate_vat_invoices
    from crud.finance.tax_declarations import calculate_vat_segment
    from policy.vat_form_2027 import resolve_form_version

    taxpayer_type = resolved["taxpayer_type"]
    period_start = resolved["start_at"]
    period_end_exclusive = resolved["end_at"]
    # 选表按税款所属期起始日，不看申报日期：更正历史属期自然落回旧表（公告第六节）
    form_version = resolve_form_version(period_start.date())

    # 锁定快照：读取所属期数据（区间左闭右开，边界与身份段一致）
    agg = aggregate_vat_invoices(db, account_id, period_start, period_end_exclusive)
    # 申报快照复用发票汇总的所属期画像，避免同一请求重复查询。
    account = agg["account"]
    profile = agg["profile"]
    if profile.vat_type != taxpayer_type:
        raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
            "period": period,
            "taxpayer_type": profile.vat_type,
        })
    carry_forward_l1, vat_result = calculate_vat_segment(db, account, period_start, agg)

    # 已关期的月报旧账若减免凭证与月度实际税额不吻合，不把新的测算冒充历史已核实；
    # 保留原账、原凭证和已有申报，要求先核定依据。未结的正常申报仍可先记录后月结。
    from enums import TaxpayerType
    if taxpayer_type == TaxpayerType.SMALL_SCALE and not resolved["is_quarter"]:
        from policy.vat_facts import ordinary_exemption_transfer_amount, resolve_small_scale_vat_policy
        from services.vat_periods import check_monthly_exemption_history
        target = ordinary_exemption_transfer_amount(
            resolve_small_scale_vat_policy(period_start.date()),
            agg["ordinary_revenue"], agg["ordinary_tax_l1"],
            ordinary_exempt=vat_result.ordinary_exempt)
        check_monthly_exemption_history(db, account_id, period, period_start.date(),
                                        period_end_exclusive.date(), target)

    # 2027 版新表：属期 ≥ 2027-01-01 时额外产出新表结构（含缺口清单）。
    # 旧表路径完全不变——新表结构是**附加**返回，不改动既有六列的语义。
    form_2027 = None
    if form_version == "2027":
        from policy.vat_declaration_2027 import DeclarationFacts, build_main_form
        form_2027 = build_main_form(
            vat_result,
            DeclarationFacts(
                total_revenue=vat_result.total_revenue_l1,
                output_tax=agg["output_tax_l1"],
                input_tax=agg["input_tax_l1"],
                prior_carry_forward=carry_forward_l1,
            ),
            period_start=period_start.date(),
        )

    # 未认证进项发票提示：列出可抵扣但未认证的专票，认证后可在下期抵扣
    uncertified = []
    for inv in agg["in_invoices"]:
        if inv.invoice_type == "special" and inv.certification_status_l3 != "certified":
            uncertified.append({
                "invoice_no": inv.invoice_no,
                "issue_date": inv.issue_date_l1.strftime("%Y-%m-%d") if inv.issue_date_l1 else None,
                "amount_without_tax": float(_d(inv.amount_without_tax_l1)),
                "tax_amount": float(_d(inv.tax_amount_l1)),
                "certification_status": inv.certification_status_l3,
                "hint": "该专票尚未认证，认证后可在下期抵扣进项税额",
            })

    return {
        "taxpayer_type": taxpayer_type,
        "form_version": form_version,
        "agg": agg,
        "vat_result": vat_result,
        "carry_forward_l1": carry_forward_l1,
        "form_2027": form_2027,
        "uncertified": uncertified,
    }


def build_vat_override_preview(db: Any, account_id: int, period: str,
                               resolved: dict, existing,
                               declared_vat_l1=None) -> dict:
    """覆盖前预览：旧快照与本次若提交会写入的值逐项对比。

    拒绝重提与 dry_run 预览共用。只报「已申报」而不报差多少时，
    用户要么盲确认、要么得自己去翻旧申报表。
    """
    facts = compute_vat_declaration_facts(db, account_id, period, resolved)
    vat_result = facts["vat_result"]
    agg = facts["agg"]
    incoming = {
        "total_revenue_l1": vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP),
        "output_tax_l1": agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "input_tax_l1": agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "carry_forward_l1": facts["carry_forward_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
        "vat_payable_l1": vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
        "declared_vat_l1": (_d(declared_vat_l1).quantize(Q2, rounding=ROUND_HALF_UP)
                            if declared_vat_l1 is not None else None),
    }
    old = {field: getattr(existing, field) for field in _VAT_OVERRIDE_FIELDS}
    return _override_payload(
        period, "增值税", existing.id, old, incoming,
        _build_override_changes(
            (field, label, old[field], incoming[field])
            for field, label in _VAT_OVERRIDE_FIELDS.items()),
        list(_VAT_OVERRIDE_SIDE_EFFECTS),
    )


def prepare_vat_declaration(db: Any, account_id: int, period: str,
                            taxpayer_type: str, force: bool,
                            allow_existing: bool = False,
                            declared_vat_l1=None):
    """VAT 申报的属期解析与重复快照预检，dry_run 与正式执行共用。

    重复且未要求覆盖时，拒绝载荷里带上旧快照与本次会写入的值的逐项差异。
    """
    from services.vat_periods import resolve_vat_period, require_cycle_evidence

    resolved = resolve_vat_period(
        db, account_id, period, taxpayer_type=taxpayer_type or None)
    require_cycle_evidence(db, account_id, resolved["period_start"], resolved["end_at"].date())
    existing = db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == period,
    ).first()
    if existing and not force and not allow_existing:
        raise BusinessError(
            code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED,
            data=build_vat_override_preview(
                db, account_id, period, resolved, existing, declared_vat_l1),
        )
    return resolved, existing


@register(DeclareVAT)
class DeclareVATHandler(CommandHandler):
    # 申报快照七列在此固化：销项（含专票销项）/进项来自发票汇总，建议应纳与留抵来自政策计算，
    # declared_vat_l1 是实际申报数（缺证留空，缴款基准回落建议值）。
    @writes(VATDeclaration.total_revenue_l1)
    @writes(VATDeclaration.output_tax_l1)
    @writes(VATDeclaration.output_tax_special_l1)
    @writes(VATDeclaration.input_tax_l1)
    @writes(VATDeclaration.vat_payable_l1)
    @writes(VATDeclaration.declared_vat_l1)
    @writes(VATDeclaration.carry_forward_l1)
    def handle(self, cmd: DeclareVAT, db: Any) -> Any:
        resolved, existing = prepare_vat_declaration(
            db, cmd.account_id, cmd.period, cmd.taxpayer_type, cmd.force,
            declared_vat_l1=cmd.declared_vat_l1)
        # 快照先算后删旧行：汇总只读发票与凭证、不读本属期的旧申报行，先后顺序不改变
        # 结果；先算让「覆盖前报差异」与正式申报共用同一份口径，也避免拒绝路径另算一份。
        facts = compute_vat_declaration_facts(db, cmd.account_id, cmd.period, resolved)
        taxpayer_type = facts["taxpayer_type"]
        period_end = resolved["period_end"]
        form_version = facts["form_version"]
        agg = facts["agg"]
        vat_result = facts["vat_result"]
        carry_forward_l1 = facts["carry_forward_l1"]
        form_2027 = facts["form_2027"]

        if existing:
            # BR-REV: 删除前冲红 vat_transfer_out 凭证，避免 dangling AccountMove 导致 BS 不平
            from finance_integration import reverse_journal
            # period_hash 已在模块顶部导入；函数内再导入会把它变成局部名，
            # 同一函数后面（vat_transfer_out 段）的 period_hash 调用就会 UnboundLocalError。
            reverse_journal(
                db, cmd.account_id, EntityType.VAT_TRANSFER_OUT.value,
                period_hash(cmd.period, "vat_xfer"), force=True,
            )
            log_op(db, cmd.account_id, "delete", "vat_declaration", existing.id,
                   f"VAT 申报覆盖删除: 期间={cmd.period}, "
                   f"旧建议={existing.vat_payable_l1}, "
                   f"旧实际申报={existing.declared_vat_l1 if existing.declared_vat_l1 is not None else '未提供'}",
                   operator=cmd.operator)
            db.delete(existing)
            db.flush()

        declaration = VATDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            taxpayer_type=taxpayer_type,
            total_revenue_l1=vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP),
            output_tax_l1=agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
            # 小规模销项核对基数只含专票票面税额（普票可结转免税）；一般纳税人不分流，留 NULL
            output_tax_special_l1=((agg["special_tax_1pct"] + agg["special_tax_3pct"])
                                   .quantize(Q2, rounding=ROUND_HALF_UP)
                                   if taxpayer_type != "general" else None),
            output_tax_semantics=OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL,
            input_tax_l1=agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP),
            vat_payable_l1=vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
            declared_vat_l1=_d(cmd.declared_vat_l1).quantize(Q2, rounding=ROUND_HALF_UP) if cmd.declared_vat_l1 is not None else None,
            carry_forward_l1=carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP),
            period_start=resolved["period_start"],
            period_end=resolved["period_end"],
            declared_at=_as_datetime(cmd.declared_at),
            source_evidence=cmd.source_evidence,
            form_version=form_version,
            verification_status="verified" if cmd.declared_vat_l1 is not None else "pending",
            snapshot_at=datetime.now(),
        )
        db.add(declaration)
        db.flush()

        # 一般纳税人：自动执行 vat_transfer_out（幂等）
        if taxpayer_type != "small_scale" and vat_result.tax_payable > 0:
            from models_finance import AccountMove as _AM
            ledger_id = get_or_create_ledger_id(db, cmd.account_id)
            existing_move = db.query(_AM).filter(
                _AM.ledger_id == ledger_id,
                _AM.source_type == EntityType.VAT_TRANSFER_OUT.value,
                _AM.source_id == period_hash(cmd.period, "vat_xfer"),
                _AM.is_reversal == False,
            ).first()

            if not existing_move:
                post_journal(db, cmd.account_id, EntityType.VAT_TRANSFER_OUT.value, {
                    "amount": vat_result.tax_payable,
                    "date": period_end,
                    "source_model": EntityType.VAT_TRANSFER_OUT.value,
                    "source_id": period_hash(cmd.period, "vat_xfer"),
                })

        log_op(db, cmd.account_id, "create", "vat_declaration", declaration.id,
             f"VAT 申报声明: 期间={cmd.period}, 建议={vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP)}, "
             f"实际申报={declaration.declared_vat_l1 if declaration.declared_vat_l1 is not None else '未提供'}, "
             f"核实状态={declaration.verification_status}", operator=cmd.operator)
        db.flush()

        # 未认证进项发票提示（随快照口径一起算好）：可抵扣但尚未认证的专票
        uncertified = facts["uncertified"]

        return {
            "id": declaration.id,
            "period": cmd.period,
            "taxpayer_type": taxpayer_type,
            "period_start": resolved["period_start"].isoformat(),
            "period_end": resolved["period_end"].isoformat(),
            "legacy_period": False,
            "vat_payable_l1": float(vat_result.tax_payable.quantize(Q2, rounding=ROUND_HALF_UP)),
            "total_revenue_l1": float(vat_result.total_revenue_l1.quantize(Q2, rounding=ROUND_HALF_UP)),
            "output_tax_l1": float(agg["output_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)),
            "input_tax_l1": float(agg["input_tax_l1"].quantize(Q2, rounding=ROUND_HALF_UP)),
            "carry_forward_l1": float(carry_forward_l1.quantize(Q2, rounding=ROUND_HALF_UP)),
            "policy_period": vat_result.policy_period,
            "threshold_amount": vat_result.threshold_amount,
            "threshold_inclusive": vat_result.threshold_inclusive,
            "is_at_or_above_threshold": vat_result.is_at_or_above_threshold,
            "ordinary_tax": float(vat_result.ordinary_tax.quantize(Q2, rounding=ROUND_HALF_UP)),
            "special_tax_1pct": float(vat_result.special_tax_1pct.quantize(Q2, rounding=ROUND_HALF_UP)),
            "special_tax_3pct": float(vat_result.special_tax_3pct.quantize(Q2, rounding=ROUND_HALF_UP)),
            "reduction_item": vat_result.reduction_item,
            "declared_vat_l1": float(declaration.declared_vat_l1) if declaration.declared_vat_l1 is not None else None,
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "source_evidence": declaration.source_evidence,
            "form_version": form_version,
            # 2027 版新表结构（含缺口清单）；2026 及以前属期为 None，前端不渲染新表
            "form_2027": form_2027,
            "verification_status": declaration.verification_status,
            "snapshot_at": declaration.snapshot_at.isoformat(),
            "uncertified_invoices": uncertified,
        }


# ── 企业所得税预缴声明 ──

_ANNUAL_PERIOD_PATTERN = re.compile(r"^\d{4}$")

# 官方可选金额字段的展示名：缺项标注与核验说明用中文，英文字段名留在 data 供程序判断
_OFFICIAL_FIELD_LABELS = {
    "actual_tax_payable": "实际应纳所得税额",
    "declared_prepaid_cumulative": "本年累计已预缴所得税额",
    "reduction_amount": "减免所得税额",
    "tax_supplement": "应补（退）所得税额",
}


def _fact_or_none(value) -> Optional[Decimal]:
    """官方申报事实列的入库形态：传了按分量化保存，没传保持 None（缺项待核）。

    0 是金额值不是空值；缺值不写「看起来中性」的默认值（G-40）。
    """
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _q2_fact(value) -> Optional[Decimal]:
    """官方事实列的输出形态：None 保持 None，不折 0。"""
    if value is None:
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _fact_display(value) -> str:
    """官方事实列的审计展示：缺项写「未录入」，不把缺失显示成 0。"""
    if value is None:
        return "未录入"
    return str(_d(value).quantize(Q2, rounding=ROUND_HALF_UP))


def _parse_quarter_period(period: str):
    """解析企业所得税申报属期：YYYY-Qn（季度预缴）或 YYYY（年度汇算清缴）。

    年度属期返回 (year, None, 1月1日, 12月31日)；quarter=None 由
    generate_income_tax_prepayment 展开为全年测算。
    """
    if isinstance(period, str) and _ANNUAL_PERIOD_PATTERN.match(period):
        year = int(period)
        return year, None, date(year, 1, 1), date(year, 12, 31)
    if not isinstance(period, str) or "-Q" not in period:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，如 2026-Q3 / 2026"},
        )
    year_s, quarter_s = period.split("-Q", 1)
    try:
        year, quarter = int(year_s), int(quarter_s)
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，如 2026-Q3 / 2026"},
        )
    if len(year_s) != 4 or quarter not in (1, 2, 3, 4):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "企业所得税申报属期必须为 YYYY-Qn 或 YYYY 格式，季度取 1-4，如 2026-Q3"},
        )
    start, end_exclusive = quarter_bounds(year, quarter)
    return year, quarter, start.date(), (end_exclusive - timedelta(days=1)).date()


def validate_income_tax_fact_formula(quarter, actual_tax_payable,
                                     declared_prepaid_cumulative, tax_supplement,
                                     special_business_prepaid):
    """按官方申报字段核验应补（退）公式，dry_run 与正式执行共用。"""
    due_row = "A100000 第38行" if quarter is None else "A200000 第32行"
    formula_missing = [name for name, value in (
        ("actual_tax_payable", actual_tax_payable),
        ("declared_prepaid_cumulative", declared_prepaid_cumulative),
        ("tax_supplement", tax_supplement),
    ) if value is None]
    if formula_missing:
        return False, due_row, formula_missing
    if quarter is None:
        expected_supplement = (
            actual_tax_payable - declared_prepaid_cumulative).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        expected_supplement = (
            actual_tax_payable - declared_prepaid_cumulative
            - special_business_prepaid).quantize(Q2, rounding=ROUND_HALF_UP)
    if tax_supplement != expected_supplement:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"{due_row}与官方申报字段不一致：官方本年累计实际应纳 {actual_tax_payable} "
                f"- 官方本年累计已预缴 {declared_prepaid_cumulative} - 特定业务预缴 {special_business_prepaid} "
                f"= {expected_supplement}，但官方应补（退）录入 {tax_supplement}"
            )},
            ai_instruction=(
                f"STOP_RETRYING. 官方申报字段自相矛盾，请按 {due_row} 口径核对原表，"
                "不修改官方金额凑平。"),
        )
    return True, due_row, formula_missing


# 覆盖差异的比对列：官方申报事实的五列（行次写进 label，用户对着一说就认得）
_INCOME_OVERRIDE_FIELDS = {
    "actual_tax_payable_l1": "实际应纳所得税额（第27行）",
    "reduction_amount_l1": "减免所得税额（第28行）",
    "declared_prepaid_cumulative_l1": "本年累计已预缴所得税额（第30行）",
    "special_business_prepaid_l1": "特定业务预缴所得税额（第31行）",
    "tax_supplement_l1": "本期应补（退）所得税额（第32行）",
}

_INCOME_OVERRIDE_SIDE_EFFECTS = (
    "删除该属期的旧申报快照及其申报证据（来源证据、申报日期一并丢失）",
    "按系统测算重新生成快照的对照列（收入、成本、实际利润、税率）",
    "不影响已生成的凭证：所得税计提凭证由月结产生，申报快照不改动账面",
)


def _income_tax_incoming_facts(source) -> dict:
    """本次提交会写入的官方事实列：覆盖差异对比与正式入库共用同一份取值。"""
    return {
        "actual_tax_payable_l1": _fact_or_none(source.actual_tax_payable),
        "reduction_amount_l1": _fact_or_none(source.reduction_amount),
        "declared_prepaid_cumulative_l1": _fact_or_none(
            source.declared_prepaid_cumulative),
        "special_business_prepaid_l1": _d(
            source.special_business_prepaid).quantize(Q2, rounding=ROUND_HALF_UP),
        "tax_supplement_l1": _fact_or_none(source.tax_supplement),
    }


def build_income_tax_override_preview(existing, incoming: dict) -> dict:
    """覆盖前预览：旧申报事实与本次提交的值逐项对比（所得税全部是外部事实）。"""
    old = _income_tax_existing_facts(existing)
    return _override_payload(
        existing.period, "企业所得税", existing.id, old, incoming,
        _build_override_changes(
            (field, label, old[field], incoming[field])
            for field, label in _INCOME_OVERRIDE_FIELDS.items()),
        list(_INCOME_OVERRIDE_SIDE_EFFECTS),
    )


def _income_tax_existing_facts(existing) -> dict:
    """旧申报快照里参与覆盖对比的官方事实列。"""
    return {field: getattr(existing, field) for field in _INCOME_OVERRIDE_FIELDS}


def prepare_income_tax_declaration(db: Any, account_id: int, period: str, force: bool,
                                   allow_existing: bool = False,
                                   incoming: Optional[dict] = None):
    """所得税申报的属期解析与重复快照预检，dry_run 与正式执行共用。

    重复且未要求覆盖时，拒绝载荷里带上旧申报与本次提交的值的逐项差异；
    `incoming` 省略时只报旧快照（差异列表为空），不猜本次要写入什么。
    """
    parsed = _parse_quarter_period(period)
    existing = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == account_id,
        IncomeTaxDeclaration.period == period,
    ).first()
    if existing and not force and not allow_existing:
        if incoming is None:
            # 拿不到「本次会写入什么」时只报旧快照，并显式标注无法对比；
            # 空 changes 不能被读成「没有差异」，否则会误导成可以放心覆盖。
            data = _override_payload(
                period, "企业所得税", existing.id,
                _income_tax_existing_facts(existing), {},
                [], list(_INCOME_OVERRIDE_SIDE_EFFECTS))
            data["incoming_unavailable"] = (
                "调用方未提供本次将写入的金额，无法逐项对比；只有旧快照")
            raise BusinessError(
                code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED, data=data)
        raise BusinessError(
            code=ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED,
            data=build_income_tax_override_preview(existing, incoming),
        )
    return parsed, existing


@dataclass(kw_only=True)
class DeclareIncomeTax(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    force: bool = False
    declared_prepaid_cumulative: Optional[Decimal] = None
    tax_supplement: Optional[Decimal] = None
    actual_tax_payable: Optional[Decimal] = None
    reduction_amount: Optional[Decimal] = None
    special_business_prepaid: Decimal
    form_version: str = ""
    source_evidence: str = ""
    notes: str = ""
    declared_at: Optional[datetime] = None


@register(DeclareIncomeTax)
class DeclareIncomeTaxHandler(CommandHandler):
    # A200000/A100000 行次快照在此固化：第 1~4 行/实际利润额来自系统测算（对照槽位），
    # 官方金额字段（实际应纳、累计已预缴、减免、应补退）传入即原样保存为外部申报
    # 事实，未录入的官方列保持 NULL 标缺项待核，不由系统测算顶替。
    @writes(IncomeTaxDeclaration.operating_revenue_l1)
    @writes(IncomeTaxDeclaration.operating_cost_l1)
    @writes(IncomeTaxDeclaration.tax_and_surcharge_l1)
    @writes(IncomeTaxDeclaration.operating_expenses_l1)
    @writes(IncomeTaxDeclaration.actual_profit_l1)
    @writes(IncomeTaxDeclaration.tax_rate_l1)
    @writes(IncomeTaxDeclaration.tax_payable_l1)
    @writes(IncomeTaxDeclaration.reduction_amount_l1)
    @writes(IncomeTaxDeclaration.actual_tax_payable_l1)
    @writes(IncomeTaxDeclaration.cumulative_actual_tax_payable_l1)
    @writes(IncomeTaxDeclaration.declared_prepaid_cumulative_l1)
    @writes(IncomeTaxDeclaration.special_business_prepaid_l1)
    @writes(IncomeTaxDeclaration.tax_supplement_l1)
    def handle(self, cmd: DeclareIncomeTax, db: Any) -> Any:
        import models
        from crud.finance.tax_declarations import generate_income_tax_prepayment

        incoming = _income_tax_incoming_facts(cmd)
        (year, quarter, period_start, period_end), existing = prepare_income_tax_declaration(
            db, cmd.account_id, cmd.period, cmd.force, incoming=incoming)
        account = db.query(models.Account).filter(models.Account.id == cmd.account_id).first()
        if not account:
            raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

        if existing:
            log_op(
                db, cmd.account_id, "delete", "income_tax_declaration", existing.id,
                f"所得税申报覆盖删除: 期间={cmd.period}, "
                f"旧第30行={_fact_display(existing.declared_prepaid_cumulative_l1)}, "
                f"旧第32行={_fact_display(existing.tax_supplement_l1)}, "
                f"旧实际应纳={_fact_display(existing.actual_tax_payable_l1)}",
                operator=cmd.operator,
            )
            db.delete(existing)
            db.flush()

        system = generate_income_tax_prepayment(db, cmd.account_id, year, quarter)
        # 预缴口径按所属期画像，主体类型变更后回溯历史季度不失真。
        import models
        account = db.query(models.Account).filter(models.Account.id == cmd.account_id).first()
        identity = resolve_identity_for_period_by_account(
            db, cmd.account_id, period_start, period_end)
        profile = build_profile(
            account, period_start, vat_type_override=identity["taxpayer_type_l3"],
            surcharge_halved_l3=account.surcharge_halved_l3 if account else None)

        # 官方申报事实逐列原样保存：传了存值，没传保持 None（缺项待核）。
        # 0 是金额值不是空值；负应补退按原表多缴/退税语义保存。
        # 金额统一从 incoming 取：覆盖拒绝时的差异对比与这里入库用的是同一份取值。
        declared_prepaid = incoming["declared_prepaid_cumulative_l1"]
        reduction = incoming["reduction_amount_l1"]
        actual_tax_payable = incoming["actual_tax_payable_l1"]
        tax_supplement = incoming["tax_supplement_l1"]
        special_prepaid = incoming["special_business_prepaid_l1"]

        formula_verified, due_row, formula_missing = validate_income_tax_fact_formula(
            quarter, actual_tax_payable, declared_prepaid, tax_supplement, special_prepaid)

        # 缺项标注：缺哪个官方字段、哪项核验因此不能完成（不抛错、不补值）。
        missing_official_fields = [name for name, value in (
            ("actual_tax_payable", actual_tax_payable),
            ("declared_prepaid_cumulative", declared_prepaid),
            ("reduction_amount", reduction),
            ("tax_supplement", tax_supplement),
        ) if value is None]
        unverified = []
        if formula_missing:
            unverified.append(
                f"{due_row}公式核验未完成：缺官方"
                + "、".join(_OFFICIAL_FIELD_LABELS[name] for name in formula_missing))
        if actual_tax_payable is None or reduction is None:
            absent = [label for label, value in (
                (_OFFICIAL_FIELD_LABELS["actual_tax_payable"], actual_tax_payable),
                (_OFFICIAL_FIELD_LABELS["reduction_amount"], reduction)) if value is None]
            unverified.append("第27行（实际应纳+减免）核验未完成：缺官方" + "、".join(absent))

        declaration = IncomeTaxDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            period_start=period_start,
            period_end=period_end,
            income_type=system["income_type"],
            operating_revenue_l1=system["operating_revenue"],
            operating_cost_l1=system["operating_cost"],
            tax_and_surcharge_l1=system["tax_and_surcharge"],
            operating_expenses_l1=system["operating_expenses"],
            actual_profit_l1=system["actual_profit"],
            tax_rate_l1=_d(system["tax_rate"]).quantize(TAX_RATE_QUANT, rounding=ROUND_HALF_UP),
            # 第27行（A100000 第30行）＝实际应纳+减免：两个官方成分都传了才存官方和，
            # 任一缺失保持 None，不拼系统值。
            tax_payable_l1=(None if actual_tax_payable is None or reduction is None
                            else (actual_tax_payable + reduction).quantize(Q2, rounding=ROUND_HALF_UP)),
            reduction_amount_l1=reduction,
            actual_tax_payable_l1=actual_tax_payable,
            # 官方申报表的金额列即本年累计口径：传了官方实际应纳，累计列存同一官方值；
            # 未传保持 None，不再用「订正差额」推算（GT-D12 旧口径见 fact_source）。
            cumulative_actual_tax_payable_l1=actual_tax_payable,
            declared_prepaid_cumulative_l1=declared_prepaid,
            special_business_prepaid_l1=special_prepaid,
            tax_supplement_l1=tax_supplement,
            fact_source="official",
            # 表单编号默认按属期分表（#299）：季度预缴 A200000 / 年度汇算清缴 A100000
            form_version=cmd.form_version or ("A100000" if quarter is None else "A200000"),
            source_evidence=cmd.source_evidence,
            notes=cmd.notes,
            # 申报日期缺证留空：历史快照的真实申报日不可考时不写「今天」
            declared_at=_as_datetime(cmd.declared_at),
            snapshot_at=datetime.now(),
        )
        db.add(declaration)
        db.flush()

        log_op(db, cmd.account_id, "create", "income_tax_declaration", declaration.id,
               f"所得税申报声明: 期间={cmd.period}, 第32行={_fact_display(tax_supplement)}, "
               f"官方事实={bool(cmd.actual_tax_payable is not None or cmd.declared_prepaid_cumulative is not None or cmd.reduction_amount is not None or cmd.tax_supplement is not None)}",
               operator=cmd.operator)
        db.flush()

        declaration_data = {
            "id": declaration.id,
            "period": cmd.period,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "income_type": declaration.income_type,
            "operating_revenue_l1": _d(declaration.operating_revenue_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "operating_cost_l1": _d(declaration.operating_cost_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_and_surcharge_l1": _d(declaration.tax_and_surcharge_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "operating_expenses_l1": _d(declaration.operating_expenses_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "actual_profit_l1": _d(declaration.actual_profit_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_rate_l1": _d(declaration.tax_rate_l1).quantize(TAX_RATE_QUANT, rounding=ROUND_HALF_UP),
            "tax_payable_l1": _q2_fact(declaration.tax_payable_l1),
            "reduction_amount_l1": _q2_fact(declaration.reduction_amount_l1),
            "actual_tax_payable_l1": _q2_fact(declaration.actual_tax_payable_l1),
            "cumulative_actual_tax_payable_l1": _q2_fact(declaration.cumulative_actual_tax_payable_l1),
            "declared_prepaid_cumulative_l1": _q2_fact(declaration.declared_prepaid_cumulative_l1),
            "special_business_prepaid_l1": _d(declaration.special_business_prepaid_l1).quantize(Q2, rounding=ROUND_HALF_UP),
            "tax_supplement_l1": _q2_fact(declaration.tax_supplement_l1),
            "fact_source": declaration.fact_source,
            "form_version": declaration.form_version,
            "source_evidence": declaration.source_evidence,
            "notes": declaration.notes,
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "snapshot_at": declaration.snapshot_at.isoformat(),
        }
        return {
            "declaration": declaration_data,
            "official_fact_check": {
                "formula_verified": formula_verified,
                "missing_official_fields": missing_official_fields,
                "unverified_reason": "；".join(unverified),
            },
            "system_estimate": {
                "tax_payable": system["tax_payable"],
                "actual_tax_payable": system["actual_tax_payable"],
                "cumulative_actual_tax_payable": system["cumulative_actual_tax_payable"],
                "prepaid_tax": system["prepaid_tax"],
                "tax_supplement": system["tax_supplement"],
                # GT-D10：小规模缺值时申报侧同样要带未确认标记与补录提示
                "small_micro_unconfirmed": system["small_micro_unconfirmed"],
                "small_micro_missing": system["small_micro_missing"],
                "reduction_item": system["reduction_item"],
            },
            "differences": {
                "system_vs_declared_tax_payable": (
                    None if actual_tax_payable is None
                    else (actual_tax_payable - _d(system["actual_tax_payable"])).quantize(Q2, rounding=ROUND_HALF_UP)),
                "declared_prepaid_vs_system": (
                    None if declared_prepaid is None
                    else (declared_prepaid - _d(system["prepaid_tax"])).quantize(Q2, rounding=ROUND_HALF_UP)),
            },
        }


# ── 附加税声明 ──

def prepare_surcharge_declaration(db: Any, account_id: int, period: str):
    vat_decl = db.query(VATDeclaration).filter(
        VATDeclaration.account_id == account_id,
        VATDeclaration.period == period,
    ).first()
    if not vat_decl:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"期间 {period} 的 VAT 尚未申报，请先提交 VAT 申报"},
        )
    from services.vat_periods import require_cycle_evidence
    require_cycle_evidence(db, account_id, vat_decl.period_start, vat_decl.period_end + timedelta(days=1))
    existing = db.query(SurchargeDeclaration).filter(
        SurchargeDeclaration.account_id == account_id,
        SurchargeDeclaration.period == period,
    ).first()
    return vat_decl, existing


@dataclass(kw_only=True)
class DeclareSurcharge(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    period: str = ""
    urban_construction_tax_l1: Decimal
    education_surcharge_l1: Decimal
    local_education_surcharge_l1: Decimal
    notes: str = ""
    declared_at: Optional[datetime] = None
    source_evidence: str = ""


@register(DeclareSurcharge)
class DeclareSurchargeHandler(CommandHandler):
    # 三项附加与合计在此固化（新建与冲红重建共用本函数）；计税依据优先快照
    # 增值税实际申报数（依法实际缴纳口径），缺证回落建议值——与缴款基准
    # （crud/finance/tax_declarations.py）同一双轨切换规则。
    @reads(VATDeclaration.declared_vat_l1)
    @reads(VATDeclaration.vat_payable_l1)
    @writes(SurchargeDeclaration.vat_payable_l1)
    @writes(SurchargeDeclaration.urban_construction_tax_l1)
    @writes(SurchargeDeclaration.education_surcharge_l1)
    @writes(SurchargeDeclaration.local_education_surcharge_l1)
    @writes(SurchargeDeclaration.total_l1)
    def handle(self, cmd: DeclareSurcharge, db: Any) -> Any:

        vat_decl, existing = prepare_surcharge_declaration(
            db, cmd.account_id, cmd.period)

        # 计税依据双轨：有实际申报数快照实际数，缺证回落建议值（快照列是
        # Numeric(14,2)，两侧入库前均已 quantize 到分）。
        surcharge_base = (vat_decl.declared_vat_l1 if vat_decl.declared_vat_l1 is not None
                          else vat_decl.vat_payable_l1)

        # 查是否已存在（幂等）
        existing = db.query(SurchargeDeclaration).filter(
            SurchargeDeclaration.account_id == cmd.account_id,
            SurchargeDeclaration.period == cmd.period,
        ).first()

        total = cmd.urban_construction_tax_l1 + cmd.education_surcharge_l1 + cmd.local_education_surcharge_l1

        if existing:
            # 已有 → 冲红旧凭证 + 重建（BR-REV: 替代旧 delta 模式，避免凭证累计叠加）
            # 证据字段（declared_at/来源/待核）随本次申报全量更新，与金额是否变化无关——
            # 存量订正（金额不变、只补申报事实）也走这里；前端订正弹窗负责预填旧证据。
            existing.declared_at = _as_datetime(cmd.declared_at)
            existing.source_evidence = cmd.source_evidence
            if cmd.notes:
                existing.notes = cmd.notes
            existing.verification_status = "verified" if cmd.declared_at else "pending"
            old_total = existing.total_l1
            delta = total - old_total
            if delta == 0:
                log_op(db, cmd.account_id, "update", "surcharge_declaration", existing.id,
                     f"附加税证据订正(金额不变): 期间={cmd.period}, "
                     f"申报日={_as_datetime(cmd.declared_at).isoformat() if cmd.declared_at else '未提供'}, "
                     f"核实状态={existing.verification_status}", operator=cmd.operator)
                return {
                    "id": existing.id,
                    "period": cmd.period,
                    "total": float(total),
                    "posted": "no_change",
                    "declared_at": existing.declared_at.isoformat() if existing.declared_at else None,
                    "source_evidence": existing.source_evidence,
                    "verification_status": existing.verification_status,
                }
            # 冲红原 tax_surcharge 凭证
            from finance_integration import reverse_journal
            reverse_journal(db, cmd.account_id, EntityType.TAX_SURCHARGE.value,
                            period_hash(cmd.period, "surcharge"), force=True)
            # 更新声明值
            existing.urban_construction_tax_l1 = cmd.urban_construction_tax_l1
            existing.education_surcharge_l1 = cmd.education_surcharge_l1
            existing.local_education_surcharge_l1 = cmd.local_education_surcharge_l1
            existing.total_l1 = total
            existing.vat_payable_l1 = surcharge_base
            existing.notes = cmd.notes or existing.notes
            db.flush()
            # 重新过账（force=True 跳过幂等防御）
            _post_surcharge_journal(db, cmd.account_id, cmd.period, vat_decl.period_end,
                                     cmd.urban_construction_tax_l1, cmd.education_surcharge_l1, cmd.local_education_surcharge_l1)
            _cascade_fix(db, cmd.account_id, cmd.period)
            log_op(db, cmd.account_id, "update", "surcharge_declaration", existing.id,
                 f"附加税更新(冲红+重建): 期间={cmd.period}, 金额={total}", operator=cmd.operator)
            db.flush()
            return {
                "id": existing.id,
                "period": cmd.period,
                "total": float(total),
                "posted": "reverse_and_rebuild",
                "declared_at": existing.declared_at.isoformat() if existing.declared_at else None,
                "source_evidence": existing.source_evidence,
                "verification_status": existing.verification_status,
            }

        # 新建
        declaration = SurchargeDeclaration(
            account_id=cmd.account_id,
            period=cmd.period,
            vat_declaration_id=vat_decl.id,
            vat_payable_l1=surcharge_base,
            urban_construction_tax_l1=cmd.urban_construction_tax_l1,
            education_surcharge_l1=cmd.education_surcharge_l1,
            local_education_surcharge_l1=cmd.local_education_surcharge_l1,
            total_l1=total,
            declared_at=_as_datetime(cmd.declared_at),
            source_evidence=cmd.source_evidence,
            verification_status="verified" if cmd.declared_at else "pending",
            notes=cmd.notes,
            status="posted",
        )
        db.add(declaration)
        db.flush()

        # 过账附加税分录
        _post_surcharge_journal(db, cmd.account_id, cmd.period, vat_decl.period_end,
                                 cmd.urban_construction_tax_l1, cmd.education_surcharge_l1, cmd.local_education_surcharge_l1)

        # 级联修正
        fix_result = _cascade_fix(db, cmd.account_id, cmd.period)

        log_op(db, cmd.account_id, "create", "surcharge_declaration", declaration.id,
             f"附加税声明: 期间={cmd.period}, 合计={total}, 级联修正={fix_result}", operator=cmd.operator)
        db.flush()

        return {
            "id": declaration.id,
            "period": cmd.period,
            "vat_payable_l1": float(declaration.vat_payable_l1),
            "urban_construction_tax_l1": float(cmd.urban_construction_tax_l1),
            "education_surcharge_l1": float(cmd.education_surcharge_l1),
            "local_education_surcharge_l1": float(cmd.local_education_surcharge_l1),
            "total": float(total),
            "declared_at": declaration.declared_at.isoformat() if declaration.declared_at else None,
            "source_evidence": declaration.source_evidence,
            "verification_status": declaration.verification_status,
            "posted": "new",
            "cascade": fix_result,
        }


def _post_surcharge_journal(db: Session, account_id: int, period: str,
                             period_end: datetime,
                             urban: Decimal, education: Decimal, local_education: Decimal):
    """过账附加税分录（dr 6403xx cr 2221xx）"""
    taxes = {}
    if urban > 0:
        taxes[TAX_SURCHARGE_CITY_CONSTRUCTION] = urban
    if education > 0:
        taxes[TAX_SURCHARGE_EDUCATION] = education
    if local_education > 0:
        taxes[TAX_SURCHARGE_LOCAL_EDUCATION] = local_education
    if not taxes:
        return

    post_journal(db, account_id, EntityType.TAX_SURCHARGE.value, {
        "taxes": taxes,
        "date": period_end,
        "source_model": EntityType.TAX_SURCHARGE.value,
        "source_id": period_hash(period, "surcharge"),
    }, force=True)


def _cascade_fix(db: Session, account_id: int, period: str) -> dict:
    """级联修正：检测 period_close + income_tax 并重跑/调整

    对于季度 period（如 "2025-Q4"），转换为季度末月度 period（如 "2025-12"），
    因为 PeriodCloseEngine 和所得税 source_id 都使用月度 period 格式。
    附加税凭证日期 = 季度末月末日，所以只需重跑季度末月的 period_close。
    """
    from models_finance import AccountMove
    from utils.period import month_period_of, parse_period, parse_quarter, quarter_end_date

    # 季度 period → 月度 period（取季度末月）
    if "Q" in period:
        year, q = parse_quarter(period)
        monthly_period = month_period_of(quarter_end_date(year, q))
    else:
        monthly_period = period
    period_start, close_dt = parse_period(monthly_period)
    result = {"period_close_rerun": False, "income_tax_adjusted": 0}

    # ── 第 1 步：先调整所得税（必须在 period_close 重跑之前）──
    ledger_id = get_or_create_ledger_id(db, account_id)
    income_exists = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type.in_([EntityType.TAX_INCOME.value, EntityType.TAX_INCOME_REVERSAL.value]),
        AccountMove.date_l1 >= period_start.date(),
        AccountMove.date_l1 <= close_dt.date(),
    ).first()

    if income_exists:
        try:
            from accounting_engine import is_prior_year_period
            from engine_income_tax import IncomeTaxEngine, assert_income_tax_postable
            from engine_tax import TaxAccrualEngine
            r = IncomeTaxEngine(db).calculate(account_id, monthly_period)
            # 资格待核闸门（P0-1）：小微资格未确认且差额非零时不自动过账，
            # 级联修正整体失败回滚（附加税补录一并中断——不确定不自动入账）。
            assert_income_tax_postable(r, monthly_period)
            if r.delta_l2 != 0:
                if is_prior_year_period(period_start.date()):
                    TaxAccrualEngine(db)._post_prior_year_income_tax(
                        account_id, monthly_period, close_dt, abs(r.delta_l2),
                        target=r.tax_payable_l2, reverse=r.delta_l2 < 0,
                        ledger_id=ledger_id,
                    )
                elif r.delta_l2 > 0:
                    post_journal(db, account_id, EntityType.TAX_INCOME.value, {
                        "amount": r.delta_l2, "date": close_dt,
                        "source_model": EntityType.TAX_INCOME.value,
                        # 与月结计提共用同一后缀幂等键（G-T4-1）：差额变化出新键，
                        # 级联修正重复执行靠 delta==0 守卫，不再重复固定键
                        "source_id": TaxAccrualEngine(db)._current_year_income_source_id(
                            ledger_id, monthly_period, period_start, close_dt,
                            target=r.tax_payable_l2, amount=r.delta_l2, reverse=False),
                    }, force=True)
                else:
                    post_journal(db, account_id, EntityType.TAX_INCOME_REVERSAL.value, {
                        "amount": abs(r.delta_l2), "date": close_dt,
                        "source_model": EntityType.TAX_INCOME_REVERSAL.value,
                        "source_id": TaxAccrualEngine(db)._current_year_income_source_id(
                            ledger_id, monthly_period, period_start, close_dt,
                            target=r.tax_payable_l2, amount=abs(r.delta_l2), reverse=True),
                    }, force=True)
                result["income_tax_adjusted"] = float(r.delta_l2)
        except BusinessError:
            raise
        except Exception:
            logger.exception("_cascade_fix income_tax adjustment failed for period=%s", period)
            raise

    # ── 第 2 步：重跑 period_close（将调整后的 6701 余额结转到 4103）──
    close_exists = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
        AccountMove.date_l1 >= period_start.date(),
        AccountMove.date_l1 <= close_dt.date(),
    ).first()

    if close_exists:
        try:
            from finance_orchestrator import FinanceOrchestrator
            FinanceOrchestrator(db, account_id).close_period(monthly_period, force=True)
            result["period_close_rerun"] = True
        except Exception:
            logger.exception("_cascade_fix period_close rerun failed for period=%s", period)
            raise

    return result