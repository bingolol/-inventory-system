"""policy_engine 单元测试 — 增值税 / 企业所得税政策计算（单一真相源）

由 test_accounting_engine.py 迁移而来（原 AccountingEngine.calculate_vat /
calculate_income_tax 桥接已删除，测试直接覆盖 policy_engine 真实现）。
断言语义与原测试保持一致。
"""

from datetime import date
from decimal import Decimal

import pytest

from policy.entity_profile import EntityProfile
from policy.policy_engine import calculate_vat, calculate_income_tax
from errors import BusinessError


def _small_scale_profile() -> EntityProfile:
    return EntityProfile(
        vat_type="small_scale", income_type="small_micro",
        surcharge_halved_l3=True, effective_date=date(2026, 6, 30),
    )


def _general_profile() -> EntityProfile:
    return EntityProfile(
        vat_type="general", income_type="general",
        surcharge_halved_l3=False, effective_date=date(2026, 6, 30),
    )


def _income_profile(income_type: str) -> EntityProfile:
    return EntityProfile(
        vat_type="small_scale" if income_type == "small_micro" else "general",
        income_type=income_type,
        surcharge_halved_l3=(income_type != "general"),
        effective_date=date(2026, 6, 30),
        # GT-D10：小微判定还需从业人数与资产总额；这两个用例验证 GT-D02 收敛，
        # 按满足条件的采集值构造（缺值场景另见 test_small_micro_conditions_gt_d10）。
        employee_count=10,
        total_assets=Decimal("1000000"),
    )


# ═══════════════════════════════════════════════════════════
# 增值税：小规模纳税人
# ═══════════════════════════════════════════════════════════

@pytest.mark.golden
def test_calculate_vat_small_scale_reduced_rate():
    """小规模纳税人：超过季度免征额后按 3% 减按 1% 征收。

    原来这条入参是 10 万（季度 ≤30 万），实际走的是免征分支，
    docstring 说的「减按 1%」从未执行。改成 40 万：超过免征额，
    才真正走到减按 1% 的计税路径。
    """
    # 取档必须带属期：缺值即拒（§2.9），不再回落到「今天」
    result = calculate_vat(
        profile=_small_scale_profile(),
        total_revenue_l1=Decimal('400000'),
        ref_date=date(2025, 12, 31),
    )
    # 40 万 × 1% = 4000（不是 3% 的 12000）
    # tax_rate 回显的是名义征收率 3%，减按 1% 体现在 tax_payable 上
    assert result.tax_rate == Decimal('0.03'), result.tax_rate
    assert result.tax_payable == Decimal('4000.00'), result.tax_payable
    # 减征额 = 按 3% 算的 12000 − 实缴 4000 = 8000
    assert result.reduction_amount == Decimal('8000.00'), result.reduction_amount


def test_calculate_vat_small_scale_quarterly_exemption():
    """小规模纳税人：季度销售额不超过 30 万（含本数），普票免征。

    原函数名写 monthly（按月），但入参与口径都是季度——
    小规模本来就是按季申报，名字与数据不符。
    只断 tax_payable == 0 时，实现对任何小规模一律返回 0 也绿，
    所以同时断免税文案与「确实按季口径」。
    """
    result = calculate_vat(
        profile=_small_scale_profile(),
        total_revenue_l1=Decimal('300000'),  # 季度 30 万，正好是免征额上限
        ref_date=date(2025, 12, 31),
    )
    assert result.tax_payable == Decimal('0.00')
    assert "免征增值税" in result.reduction_item, result.reduction_item
    # 附加税已迁移至 SurchargeDeclaration L1 用户录入，引擎不再计算


def test_calculate_vat_invalid_type():
    """无效纳税人类型 → 抛出 BusinessError"""
    profile = EntityProfile(
        vat_type="invalid", income_type="small_micro",
        surcharge_halved_l3=True, effective_date=date(2026, 6, 30),
    )
    with pytest.raises(BusinessError):
        calculate_vat(
            profile=profile,
            total_revenue_l1=Decimal('100000'),
        )


# ═══════════════════════════════════════════════════════════
# 增值税：一般纳税人（销项-进项）
# ═══════════════════════════════════════════════════════════

@pytest.mark.golden
def test_calculate_vat_general_taxpayer_basic():
    """一般纳税人：销项税额 - 进项税额 = 应纳税额"""
    result = calculate_vat(
        profile=_general_profile(),
        total_revenue_l1=Decimal('100000'),  # 不含税销售额
        input_tax_l1=Decimal('8000'),  # 进项税额
        output_tax_l1=Decimal('13000'),  # 销项税额（发票明细汇总）
    )
    # 销项税额 = 13000
    # 应纳税额 = 13000 - 8000 = 5000
    assert result.tax_payable_gross == Decimal('13000.00')
    assert result.tax_payable == Decimal('5000.00')
    assert result.tax_rate == Decimal('0.13')


@pytest.mark.golden
def test_calculate_vat_general_taxpayer_zero_input():
    """一般纳税人：无进项税额"""
    result = calculate_vat(
        profile=_general_profile(),
        total_revenue_l1=Decimal('100000'),
        input_tax_l1=Decimal('0'),
        output_tax_l1=Decimal('13000'),
    )
    # 销项税额 = 13000
    # 应纳税额 = 13000 - 0 = 13000
    assert result.tax_payable_gross == Decimal('13000.00')
    assert result.tax_payable == Decimal('13000.00')


@pytest.mark.golden
def test_calculate_vat_general_taxpayer_carry_forward():
    """一般纳税人：结转到下期抵扣"""
    result = calculate_vat(
        profile=_general_profile(),
        total_revenue_l1=Decimal('100000'),
        input_tax_l1=Decimal('15000'),  # 进项 > 销项
        output_tax_l1=Decimal('13000'),
    )
    assert result.tax_payable == Decimal('0.00')  # 留抵，应纳税额=0
    # 只断应纳 0 时，实现「任何情况都返回 0」也绿；
    # 留抵额必须真的是 进项 15000 − 销项 13000 = 2000
    assert result.tax_payable_gross == Decimal('13000.00'), result.tax_payable_gross
    assert (Decimal('15000') - result.tax_payable_gross) == Decimal('2000.00'), (
        f"留抵额应为 2000，实际 {Decimal('15000') - result.tax_payable_gross}")


# ═══════════════════════════════════════════════════════════
# 企业所得税
# ═══════════════════════════════════════════════════════════

def test_calculate_income_tax_small_micro_50w():
    """小型微利企业：利润50万，实际税率5%"""
    result = calculate_income_tax(
        profile=_income_profile("small_micro"),
        profit=Decimal('500000'),
    )
    # 应纳税所得额 = 500000
    # 减按25%计入 = 500000 * 25% = 125000
    # 按20%税率 = 125000 * 20% = 25000
    # 实际税负 = 25000 / 500000 = 5%
    assert result.tax_payable == Decimal('25000.00')
    assert result.tax_rate == Decimal('0.25')  # 法定税率


def test_calculate_income_tax_small_micro_200w():
    """小型微利企业：利润200万，实际税率5%"""
    result = calculate_income_tax(
        profile=_income_profile("small_micro"),
        profit=Decimal('2000000'),
    )
    # 应纳税所得额 = 2000000
    # 减按25%计入 = 2000000 * 25% = 500000
    # 按20%税率 = 500000 * 20% = 100000
    # 实际税负 = 100000 / 2000000 = 5%
    assert result.tax_payable == Decimal('100000.00')


def test_calculate_income_tax_negative_profit():
    """负利润（亏损）→ 不计提所得税，返回0（不抛异常）

    依据：《小企业会计准则》§5.5 亏损不缴税
    与 engine_income_tax 的 max(cumulative_profit * rate, 0) 逻辑一致
    """
    result = calculate_income_tax(
        profile=_income_profile("small_micro"),
        profit=Decimal('-100000'),
    )
    assert result.tax_payable == Decimal('0')
    assert result.actual_tax == Decimal('0')
    assert "亏损" in result.reduction_item


def test_calculate_income_tax_general_25pct():
    """一般企业：利润超过小微门槛（300 万），按法定 25% 计税"""
    result = calculate_income_tax(
        profile=_income_profile("general"),
        profit=Decimal('3500000'),
    )
    # 应纳税额 = 3500000 × 25% = 875000
    assert result.tax_payable == Decimal('875000.00')
    assert result.tax_rate == Decimal('0.25')
    assert result.applied_income_type == "general"
    assert result.reduction_amount == Decimal('0.00')


def test_general_profile_within_threshold_uses_small_micro():
    """缺陷 GT-D02 收敛：一般纳税人画像 + 利润 ≤300 万，统一在政策引擎判定小微。

    月结与 A200000 申报表都调用 calculate_income_tax，判定只此一处；
    修复前申报表路径不 refine，同一事实会按 25% 算出 4 倍税额、减免填 0。
    """
    result = calculate_income_tax(
        profile=_income_profile("general"),
        profit=Decimal('16812.80'),
    )
    # 16812.80 × 25% × 20% = 840.64；减免 = 法定 4203.20 − 840.64 = 3362.56
    assert result.tax_payable == Decimal('840.64')
    assert result.reduction_amount == Decimal('3362.56')
    assert result.applied_income_type == "small_micro"
    assert "小型微利企业" in result.reduction_item


@pytest.mark.parametrize("year,cycle,revenue,threshold,tax", [
    (2025, "monthly", "100000", "100000", "0.00"),
    (2025, "monthly", "100000.01", "100000", "1000.00"),
    (2026, "monthly", "99999.99", "100000", "0.00"),
    (2026, "monthly", "100000", "100000", "1000.00"),
    (2026, "monthly", "100000.01", "100000", "1000.00"),
    (2025, "quarterly", "300000", "300000", "0.00"),
    (2026, "quarterly", "299999.99", "300000", "0.00"),
    (2026, "quarterly", "300000", "300000", "3000.00"),
    (2026, "quarterly", "300000.01", "300000", "3000.00"),
])
def test_vat_cycle_thresholds_and_historical_boundaries(year, cycle, revenue, threshold, tax):
    result = calculate_vat(
        profile=_small_scale_profile(), total_revenue_l1=Decimal(revenue),
        ref_date=date(year, 6, 30), filing_cycle=cycle)
    assert result.threshold_amount == Decimal(threshold)
    assert result.tax_payable == Decimal(tax)
    assert result.ordinary_exempt == (Decimal(tax) == 0)


def test_monthly_small_scale_special_invoices_still_taxed():
    result = calculate_vat(
        profile=_small_scale_profile(), total_revenue_l1=Decimal("90000"),
        ordinary_revenue=Decimal("75000"), special_revenue_1pct=Decimal("10000"),
        special_revenue_3pct=Decimal("5000"), ref_date=date(2026, 4, 30),
        filing_cycle="monthly")
    assert result.ordinary_exempt
    assert result.ordinary_tax == 0
    assert result.special_tax_1pct == Decimal("100")
    assert result.special_tax_3pct == Decimal("150")
    assert result.tax_payable == Decimal("250")


def test_general_vat_does_not_inherit_monthly_small_scale_exemption():
    result = calculate_vat(profile=_general_profile(), total_revenue_l1=Decimal("100000"),
                           input_tax_l1=Decimal("8000"), output_tax_l1=Decimal("13000"),
                           ref_date=date(2026, 4, 30), filing_cycle="monthly")
    assert result.tax_payable == Decimal("5000")
    assert result.policy_period == "general"
