"""层 3：政策引擎（Policy Engine）— 纯函数演算核心

替代散落的 calculate_vat / calculate_income_tax，所有税率/门槛/减免从事实源取值。
输入：EntityProfile + Facts → 输出：TaxResult
"""

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from policy.vat_facts import resolve_small_scale_vat_policy
from policy.income_tax_facts import load_income_tax_facts
from policy.entity_profile import EntityProfile
from errors import BusinessError, ErrorCode
from utils import _d, Q2

logger = logging.getLogger("inventory")


@dataclass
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
    threshold_inclusive: Optional[bool] = None
    is_at_or_above_threshold: Optional[bool] = None
    ordinary_tax: Decimal = Decimal("0")
    special_tax_1pct: Decimal = Decimal("0")
    special_tax_3pct: Decimal = Decimal("0")
    ordinary_exempt: bool = False


@dataclass
class IncomeTaxResult:
    profit: Decimal
    tax_rate: Decimal
    tax_payable: Decimal
    reduction_amount: Decimal
    actual_tax: Decimal
    reduction_item: str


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
) -> VATResult:
    total_revenue_l1 = _d(total_revenue_l1)
    input_tax_l1 = _d(input_tax_l1)

    if profile.vat_type not in ("small_scale", "general"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"无效的增值税纳税人类型: {profile.vat_type}"})

    if profile.vat_type == "general":
        if output_tax_l1 is None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "一般纳税人必须提供 output_tax_l1（销项税额）"})

        tax_payable_gross = _d(output_tax_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        tax_rate = (
            (tax_payable_gross / total_revenue_l1).quantize(Decimal("0.01"))
            if total_revenue_l1 != 0
            else Decimal("0")
        )
        tax_payable = max(tax_payable_gross - input_tax_l1 - carry_forward_l1, Decimal("0"))

        return VATResult(
            total_revenue_l1=total_revenue_l1,
            tax_rate=tax_rate,
            tax_payable_gross=tax_payable_gross.quantize(Q2),
            tax_reduction=Decimal("0"),
            tax_payable=tax_payable.quantize(Q2),
            reduction_item="一般纳税人",
            reduction_amount=Decimal("0"),
            policy_period="general",
        )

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
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
            f"小规模销售额拆分合计 {split_total} 与总销售额 {total_revenue_l1} 不一致，"
            "请检查普票/专票汇总是否漏传。"
        )})

    at_or_above = policy.is_at_or_above_threshold(total_revenue_l1)
    ordinary_exempt = not at_or_above
    if ordinary_exempt:
        ordinary_tax = Decimal("0")
    else:
        ordinary_tax = (ordinary_rev * policy.reduced_rate).quantize(Q2, rounding=ROUND_HALF_UP)

    special_tax_1pct = (special_1_rev * policy.reduced_rate).quantize(Q2, rounding=ROUND_HALF_UP)
    special_tax_3pct = (special_3_rev * policy.standard_rate).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_payable = (ordinary_tax + special_tax_1pct + special_tax_3pct).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_reduction = (tax_payable_gross - tax_payable).quantize(Q2, rounding=ROUND_HALF_UP)

    threshold = f"{policy.quarterly_threshold:,.0f}"
    reduced_pct = int(policy.reduced_rate * 100)
    standard_pct = int(policy.standard_rate * 100)
    if policy.threshold_inclusive:
        if at_or_above:
            reduction_item = f"小规模纳税人季度销售额超过 {threshold} 元：全部销售额减按 {reduced_pct}% 征收"
        else:
            reduction_item = (
                f"小规模纳税人季度销售额不超过 {threshold} 元（含本数）：普票免征增值税；"
                f"专票按交易选择减按 {reduced_pct}% 或放弃减税按 {standard_pct}%"
            )
    else:
        if at_or_above:
            reduction_item = f"小规模纳税人季度销售额达到 {threshold} 元：全部销售额计税（符合条件减按 {reduced_pct}%）"
        else:
            reduction_item = (
                f"小规模纳税人季度销售额未达到 {threshold} 元：普票免征增值税；"
                f"专票按交易选择减按 {reduced_pct}% 或放弃减税按 {standard_pct}%"
            )

    return VATResult(
        total_revenue_l1=total_revenue_l1,
        tax_rate=tax_rate,
        tax_payable_gross=tax_payable_gross.quantize(Q2),
        tax_reduction=tax_reduction,
        tax_payable=tax_payable,
        reduction_item=reduction_item,
        reduction_amount=tax_reduction,
        policy_period=policy.key,
        threshold_amount=policy.quarterly_threshold,
        threshold_inclusive=policy.threshold_inclusive,
        is_at_or_above_threshold=at_or_above,
        ordinary_tax=ordinary_tax,
        special_tax_1pct=special_tax_1pct,
        special_tax_3pct=special_tax_3pct,
        ordinary_exempt=ordinary_exempt,
    )


def calculate_income_tax(
    profile: EntityProfile,
    profit: Decimal,
    ref_date: Optional[date] = None,
) -> IncomeTaxResult:
    income_facts = load_income_tax_facts(ref_date)
    profit = _d(profit)

    if profile.income_type == "personal":
        return IncomeTaxResult(
            profit=profit, tax_rate=Decimal("0"), tax_payable=Decimal("0"),
            reduction_amount=Decimal("0"), actual_tax=Decimal("0"),
            reduction_item="个体工商户缴纳个人所得税，不计提企业所得税",
        )

    if profit < Decimal("0"):
        return IncomeTaxResult(
            profit=profit, tax_rate=Decimal("0"), tax_payable=Decimal("0"),
            reduction_amount=Decimal("0"), actual_tax=Decimal("0"),
            reduction_item="亏损，不计提所得税",
        )

    statutory_rate = income_facts.statutory_rate
    reduction_amount = Decimal("0")
    reduction_item = ""

    if profile.income_type == "small_micro" and profit <= income_facts.small_micro_threshold:
        tax_payable = (profit * income_facts.small_micro_deduction_rate * income_facts.small_micro_rate).quantize(Q2, rounding=ROUND_HALF_UP)
        reduction_item = f"小型微利企业减免（≤{income_facts.small_micro_threshold}，实际税负{income_facts.small_micro_effective_rate}）"
        reduction_amount = (profit * statutory_rate - tax_payable).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        tax_payable = (profit * statutory_rate).quantize(Q2, rounding=ROUND_HALF_UP)
        if profile.income_type == "small_micro":
            reduction_item = f"不符合小型微利企业优惠条件（>{income_facts.small_micro_threshold}）"
        else:
            reduction_item = "一般企业（法定税率25%）"

    return IncomeTaxResult(
        profit=profit, tax_rate=statutory_rate, tax_payable=tax_payable,
        reduction_amount=reduction_amount, actual_tax=tax_payable,
        reduction_item=reduction_item,
    )


class PolicyEngine:
    """政策引擎实例（兼容 AccountingEngine 接口风格）"""
    @staticmethod
    def calculate_vat(*args, **kwargs) -> VATResult:
        return calculate_vat(*args, **kwargs)

    @staticmethod
    def calculate_income_tax(*args, **kwargs) -> IncomeTaxResult:
        return calculate_income_tax(*args, **kwargs)
