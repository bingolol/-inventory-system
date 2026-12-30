"""层 3：政策引擎（Policy Engine）— 纯函数演算核心

替代散落的 calculate_vat / calculate_income_tax，所有税率/门槛/减免从事实源取值。
输入：EntityProfile + Facts → 输出：TaxResult
"""

import logging
from dataclasses import replace
from utils.dataclass_compat import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from policy.vat_facts import resolve_small_scale_vat_policy
from enums import VatFilingCycle
from policy.income_tax_facts import load_income_tax_facts
from policy.entity_profile import EntityProfile, refine_small_micro, small_micro_disqualifier
from policy.qualification import (
    QUALIFICATION_STATUS_DISQUALIFIED,
    QUALIFICATION_STATUS_PENDING_REVIEW,
    QUALIFICATION_STATUS_QUALIFIED,
    QualificationAssessment,
)
from errors import BusinessError, ErrorCode
from enums import INCOME_TAX_SMALL_MICRO_CANDIDATE_TYPES, VAT_FILING_TAXPAYER_TYPES
from utils import _d, Q2

logger = logging.getLogger("inventory")


@dataclass(kw_only=True)
class VATResult:
    total_revenue_l1: Decimal
    tax_rate: Decimal
    tax_payable_gross: Decimal
    tax_reduction: Decimal
    tax_payable: Decimal
    reduction_item: str
    reduction_amount: Decimal
    policy_period: str = ""
    threshold_amount: Optional[Decimal] = None
    # True＝销售额≤阈值仍免征；False＝正好达到阈值即全额计税。
    threshold_inclusive: Optional[bool] = None
    is_at_or_above_threshold: Optional[bool] = None
    ordinary_tax: Decimal
    special_tax_1pct: Decimal
    special_tax_3pct: Decimal
    ordinary_exempt: bool = False


@dataclass
class IncomeTaxResult:
    profit: Decimal
    tax_rate: Decimal
    tax_payable: Decimal
    reduction_amount: Decimal
    actual_tax: Decimal
    reduction_item: str
    # 实际适用的所得税口径（personal/small_micro/general）：一般纳税人在利润门槛内
    # 会被收敛为 small_micro，调用方要用这一项回显，不能拿入参画像另判（D-02）
    applied_income_type: str = ""
    # GT-D10：利润在门槛内但从业人数/资产总额未采集时，小微资格未确认。
    # 调用方必须把这一项回显给用户（按 25% 预缴 + 去哪儿补录），不能静默出数。
    small_micro_unconfirmed: bool = False
    small_micro_missing: str = ""  # 未采集项中文名，逗号分隔，如「从业人数、资产总额」
    # P0-2 接线：传入 qualification 时按属期资格判定（三态）与缺失/冲突说明的
    # 结构化回显，预检/申报侧直接读字段，不再解析 reduction_item 文本；
    # qualification=None（未接线调用）时三字段为 ""/None，形状只增不改
    # （G-46：dataclass 默认值只允许显式空形态，清单字段用 None 表示未接线）。
    qualification_status: str = ""  # qualified/disqualified/pending_review，未接线为 ""
    qualification_missing_fields: Optional[List[str]] = None  # 未接线 None，接线为清单
    qualification_conflict_notes: Optional[List[str]] = None


def calculate_vat(
    profile: EntityProfile,
    total_revenue_l1: Decimal,
    input_tax_l1: Decimal = Decimal("0"),
    output_tax_l1: Optional[Decimal] = None,
    ordinary_revenue: Decimal = Decimal("0"),
    special_revenue_1pct: Decimal = Decimal("0"),
    special_revenue_3pct: Decimal = Decimal("0"),
    carry_forward_l1: Decimal = Decimal("0"),
    ref_date: Optional[date] = None,
    filing_cycle: str = VatFilingCycle.QUARTERLY,
    threshold_basis_l1: Optional[Decimal] = None,
) -> VATResult:
    total_revenue_l1 = _d(total_revenue_l1)
    input_tax_l1 = _d(input_tax_l1)

    if profile.vat_type not in VAT_FILING_TAXPAYER_TYPES:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"无效的增值税纳税人类型: {profile.vat_type}"})

    if profile.vat_type == "general":
        if output_tax_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "一般纳税人必须提供 output_tax_l1（销项税额）"})

        tax_payable_gross = _d(output_tax_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        tax_rate = (
            (tax_payable_gross / total_revenue_l1).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if total_revenue_l1 != 0
            else Decimal("0")
        )
        tax_payable = max(tax_payable_gross - input_tax_l1 - carry_forward_l1, Decimal("0"))

        return VATResult(
            total_revenue_l1=total_revenue_l1,
            tax_rate=tax_rate,
            tax_payable_gross=tax_payable_gross.quantize(Q2, rounding=ROUND_HALF_UP),
            tax_reduction=Decimal("0"),
            tax_payable=tax_payable.quantize(Q2, rounding=ROUND_HALF_UP),
            reduction_item="一般纳税人",
            reduction_amount=Decimal("0"),
            policy_period="general",ordinary_tax=Decimal("0"), special_tax_1pct=Decimal("0"), special_tax_3pct=Decimal("0"))

    policy = resolve_small_scale_vat_policy(ref_date)
    tax_rate = policy.standard_rate
    tax_payable_gross = (total_revenue_l1 * policy.standard_rate).quantize(Q2, rounding=ROUND_HALF_UP)

    ordinary_rev = _d(ordinary_revenue)
    special_1_rev = _d(special_revenue_1pct)
    special_3_rev = _d(special_revenue_3pct)

    # 兼容只传总额的旧调用：未提供任何拆分时按普票处理
    if ordinary_rev == 0 and special_1_rev == 0 and special_3_rev == 0 and total_revenue_l1 != 0:
        ordinary_rev = total_revenue_l1

    split_total = ordinary_rev + special_1_rev + special_3_rev
    if split_total != total_revenue_l1:
        raise BusinessError(code=ErrorCode.VAT_SALES_SPLIT_MISMATCH, data={
            "split_total": str(split_total),
            "total": str(total_revenue_l1),
        })

    # 月份展示属于季度申报小规模时，门槛来自完整实际申报期，金额仍是
    # 所选窗口的交易贡献；实际申报、月度累计算税默认同一总额。
    basis = total_revenue_l1 if threshold_basis_l1 is None else _d(threshold_basis_l1)
    at_or_above = policy.is_at_or_above_threshold(basis, filing_cycle)
    ordinary_exempt = not at_or_above
    if ordinary_exempt:
        ordinary_tax = Decimal("0")
    else:
        ordinary_tax = (ordinary_rev * policy.reduced_rate).quantize(Q2, rounding=ROUND_HALF_UP)

    special_tax_1pct = (special_1_rev * policy.reduced_rate).quantize(Q2, rounding=ROUND_HALF_UP)
    special_tax_3pct = (special_3_rev * policy.standard_rate).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_payable = (ordinary_tax + special_tax_1pct + special_tax_3pct).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_reduction = (tax_payable_gross - tax_payable).quantize(Q2, rounding=ROUND_HALF_UP)

    boundary = policy.threshold_rule_text(filing_cycle)
    filing_unit = "月度" if filing_cycle == VatFilingCycle.MONTHLY else "季度"
    special_rule = policy.special_invoice_rule_text()
    reduced_pct = int(policy.reduced_rate * 100)
    if at_or_above:
        reduction_item = (
            f"小规模纳税人{boundary}；本{filing_unit}已达到起征点，全部销售额计税"
            f"（符合条件减按 {reduced_pct}%）；{special_rule}"
        )
    else:
        reduction_item = (
            f"小规模纳税人{boundary}；本{filing_unit}未达到起征点，普票免征增值税；{special_rule}"
        )

    return VATResult(
        total_revenue_l1=total_revenue_l1,
        tax_rate=tax_rate,
        tax_payable_gross=tax_payable_gross.quantize(Q2, rounding=ROUND_HALF_UP),
        tax_reduction=tax_reduction,
        tax_payable=tax_payable,
        reduction_item=reduction_item,
        reduction_amount=tax_reduction,
        policy_period=policy.key,
        threshold_amount=policy.threshold_for_cycle(filing_cycle),
        threshold_inclusive=policy.exemption_includes_threshold,
        is_at_or_above_threshold=at_or_above,
        ordinary_tax=ordinary_tax,
        special_tax_1pct=special_tax_1pct,
        special_tax_3pct=special_tax_3pct,
        ordinary_exempt=ordinary_exempt,
    )


def _build_income_tax_result(
    *,
    profile: EntityProfile,
    profit: Decimal,
    tax_rate: Decimal,
    tax_payable: Decimal,
    reduction_amount: Decimal,
    reduction_item: str,
    small_micro_unconfirmed: bool,
    small_micro_missing: str,
    qualification: Optional[QualificationAssessment],
) -> IncomeTaxResult:
    """所得税结果的唯一构造接缝：资格状态只在这里落字段。

    个体工商户、亏损、正常计税三个出口都走本函数。资格三态/缺项/冲突与待核
    标记一旦在某个出口漏写，缺省值就把「待核」读成「未接线/已确认」——下游
    资格闸门（IncomeTaxResult.postable）随即放行未核实的计提与冲回。字段只从
    调用方已经算出的同一份结果取，这里不重判资格、不猜默认值；未接线
    （qualification=None）保持 ""/None 的空形态。
    """
    return IncomeTaxResult(
        profit=profit,
        tax_rate=tax_rate,
        tax_payable=tax_payable,
        reduction_amount=reduction_amount,
        actual_tax=tax_payable,
        reduction_item=reduction_item,
        applied_income_type=profile.income_type,
        small_micro_unconfirmed=small_micro_unconfirmed,
        small_micro_missing=small_micro_missing,
        qualification_status=(qualification.status
                              if qualification is not None else ""),
        qualification_missing_fields=(list(qualification.missing_fields)
                                      if qualification is not None else None),
        qualification_conflict_notes=(list(qualification.conflict_notes)
                                      if qualification is not None else None),
    )


def calculate_income_tax(
    profile: EntityProfile,
    profit: Decimal,
    ref_date: Optional[date] = None,
    apply_small_micro: bool = True,
    qualification: Optional[QualificationAssessment] = None,
) -> IncomeTaxResult:
    """计算企业所得税。

    apply_small_micro=True（默认）时，一般纳税人画像在利润门槛内收敛为小型微利，
    月结与 A200000 申报表等「实际记账」调用方共用这一判定。显式声明口径的诊断
    端点（如 /api/accounting/income-tax?income_type=general）传 False，按指定口径
    推导，不被自动收敛覆盖。

    qualification（P0-2 接线）：policy.qualification.resolve_qualification 按所属期
    解出的资格判定。传入时资格三态以它为唯一权威（契约拍板：数值与状态分离，
    PENDING_REVIEW 一律按待核处理，即使 assessment 数值齐全，不拿 assessment
    数值自行推判定），Account.employee_count_l3/total_assets_l3 不再参与判定；
    None 保留旧行为（按画像字段判定），兼容未接线调用与诊断端点。
    """
    income_facts = load_income_tax_facts(ref_date)
    profit = _d(profit)

    # 小型微利判定只在这里做一次：一般纳税人身份不排斥小微优惠，但必须同时满足
    # 利润、从业人数、资产总额三项法定条件（GT-D10）。月结（engine_income_tax）与
    # A200000 申报表（tax_declarations）都走本函数，禁止各自 refine——两边各判一次
    # 就会一边优惠一边法定（缺陷 GT-D02）。
    small_micro_reject = ""
    small_micro_unconfirmed = False
    small_micro_missing = ""
    if (qualification is not None and apply_small_micro
            and profile.income_type in INCOME_TAX_SMALL_MICRO_CANDIDATE_TYPES):
        # 资格以期间 assessment 为准：QUALIFIED 进优惠公式；DISQUALIFIED 按人核
        # 结论 25%；PENDING_REVIEW 只在利润超限时按 25% 正常（利润超限本身排除
        # 优惠，与资格资料无关），否则待核并回显 assessment 的缺失/冲突说明。
        if qualification.status == QUALIFICATION_STATUS_QUALIFIED:
            profile = replace(profile, income_type="small_micro")
        elif qualification.status == QUALIFICATION_STATUS_DISQUALIFIED:
            if profile.income_type == "small_micro":
                profile = replace(profile, income_type="general")
            small_micro_reject = qualification.reject_reason or "人工核实不符合小型微利条件"
        elif qualification.status == QUALIFICATION_STATUS_PENDING_REVIEW:
            if profit > income_facts.small_micro_threshold:
                small_micro_reject = f"年应纳税所得额超过 {income_facts.small_micro_threshold}"
            else:
                if profile.income_type == "small_micro":
                    profile = replace(profile, income_type="general")
                small_micro_unconfirmed = True
                items = list(qualification.missing_fields) or list(qualification.conflict_notes)
                small_micro_missing = "、".join(items) if items else "资格资料待核"
    elif apply_small_micro and profile.income_type in INCOME_TAX_SMALL_MICRO_CANDIDATE_TYPES:
        small_micro_reject = small_micro_disqualifier(
            profile, profit, income_facts.small_micro_threshold) or ""
        if not small_micro_reject:
            profile = refine_small_micro(profile, profit, income_facts.small_micro_threshold)
        else:
            if profile.income_type == "small_micro":
                # GT-D10：小规模只决定增值税身份，不构成所得税小微资格。
                # 任一法定条件不满足时同样按 25%，不能因为 vat_type=small_scale 直接给 5%。
                profile = replace(profile, income_type="general")
            if profit <= income_facts.small_micro_threshold:
                # GT-D10：利润在门槛内却没通过，只可能是两项事实未采集。
                # 这不是「不符合」，是「无法确认」——必须回显并提示补录，不能静默按 25%。
                missing = []
                if profile.employee_count is None:
                    missing.append("从业人数")
                if profile.total_assets is None:
                    missing.append("资产总额")
                if missing:
                    small_micro_unconfirmed = True
                    small_micro_missing = "、".join(missing)

    if profile.income_type == "personal":
        # 不适用企业所得税是主体口径，不置小微资格待核（待核标记只表示
        # 「按 25% 参考值出数、不可过账」）；结构化资格信息照常回显。
        return _build_income_tax_result(
            profile=profile, profit=profit, tax_rate=Decimal("0"),
            tax_payable=Decimal("0"), reduction_amount=Decimal("0"),
            reduction_item="个体工商户缴纳个人所得税，不计提企业所得税",
            small_micro_unconfirmed=small_micro_unconfirmed,
            small_micro_missing=small_micro_missing,
            qualification=qualification)

    if profit < Decimal("0"):
        # 亏损月份目标税额为 0，但已有计提要按差额冲回：待核标记必须随结果
        # 一起返回，否则资格闸门会把「未经核实的目标 0」当成可过账目标。
        return _build_income_tax_result(
            profile=profile, profit=profit, tax_rate=Decimal("0"),
            tax_payable=Decimal("0"), reduction_amount=Decimal("0"),
            reduction_item="亏损，不计提所得税",
            small_micro_unconfirmed=small_micro_unconfirmed,
            small_micro_missing=small_micro_missing,
            qualification=qualification)

    statutory_rate = income_facts.statutory_rate
    reduction_amount = Decimal("0")
    reduction_item = ""

    if profile.income_type == "small_micro" and profit <= income_facts.small_micro_threshold:
        tax_payable = (profit * income_facts.small_micro_deduction_rate * income_facts.small_micro_rate).quantize(Q2, rounding=ROUND_HALF_UP)
        reduction_item = f"小型微利企业减免（≤{income_facts.small_micro_threshold}，实际税负{income_facts.small_micro_effective_rate}）"
        reduction_amount = (profit * statutory_rate - tax_payable).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        tax_payable = (profit * statutory_rate).quantize(Q2, rounding=ROUND_HALF_UP)
        if small_micro_unconfirmed:
            if qualification is not None and qualification.status == QUALIFICATION_STATUS_PENDING_REVIEW:
                reduction_item = (
                    f"小微资格待核（{small_micro_missing}），按 25% 预缴出参考值，"
                    "请到账本设置补录或核实资格事实")
            else:
                reduction_item = (
                    f"小微资格未确认（{small_micro_missing}未采集），按 25% 预缴，请到账本设置补录")
        elif profile.income_type == "small_micro":
            reduction_item = f"不符合小型微利企业优惠条件（>{income_facts.small_micro_threshold}）"
        elif small_micro_reject:
            reduction_item = f"不符合小型微利企业优惠条件（{small_micro_reject}）"
        else:
            reduction_item = "一般企业（法定税率25%）"

    return _build_income_tax_result(
        profile=profile, profit=profit, tax_rate=statutory_rate,
        tax_payable=tax_payable, reduction_amount=reduction_amount,
        reduction_item=reduction_item,
        small_micro_unconfirmed=small_micro_unconfirmed,
        small_micro_missing=small_micro_missing,
        qualification=qualification)


class PolicyEngine:
    """政策引擎实例（兼容 AccountingEngine 接口风格）"""
    @staticmethod
    def calculate_vat(*args, **kwargs) -> VATResult:
        return calculate_vat(*args, **kwargs)

    @staticmethod
    def calculate_income_tax(*args, **kwargs) -> IncomeTaxResult:
        return calculate_income_tax(*args, **kwargs)
