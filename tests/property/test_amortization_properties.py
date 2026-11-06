"""无形资产年限平均法摊销性质（hypothesis property 试点）

钉引擎文档声明的公式不变量，不是具体数值：
- 月摊销额 = round2(原值 ÷ 寿命)；累计 = round2(月摊销 × min(已用, 寿命))
- 已用月数超寿命后累计封顶不再增长；累计随月数单调不减
- 净值 = 原值 - 累计（精确）

已知边界（登记为隐患，不在性质中断言"累计 ≤ 原值"）：
小原值×短寿命下 HALF_UP 月摊销取整可使累计略超原值、净值转负
（如原值 2.00、寿命 3 月：累计 2.01、净值 -0.01）。会计侧
"累计摊销不得超过原值"的约束引擎未设防，见验收报告待办。
"""
from decimal import Decimal

from hypothesis import given, settings, strategies as st

from accounting_engine import AccountingEngine
from utils.price import quantum

engine = AccountingEngine()

original_cents = st.integers(min_value=1, max_value=10**10)
lives = st.integers(min_value=1, max_value=600)
used_months = st.integers(min_value=0, max_value=1200)


def _round2(x):
    return Decimal(x).quantize(quantum(2), rounding="ROUND_HALF_UP")


@settings(max_examples=200, deadline=None)
@given(orig=original_cents.map(lambda c: Decimal(c) / 100),
       life=lives, used=used_months)
def test_amortization_follows_documented_formula(orig, life, used):
    result = engine.calculate_intangible_amortization(orig, life, used)
    monthly = _round2(orig / Decimal(life))
    actual = min(used, life)
    assert result.monthly_amortization == monthly
    assert result.accumulated_amortization == _round2(monthly * Decimal(actual))
    assert result.net_value == orig - result.accumulated_amortization


@settings(max_examples=100, deadline=None)
@given(orig=original_cents.map(lambda c: Decimal(c) / 100),
       life=lives,
       m=st.integers(min_value=0, max_value=599),
       step=st.integers(min_value=1, max_value=600))
def test_accumulated_is_monotonic_and_capped(orig, life, m, step):
    """已用月数增加，累计单调不减；越过寿命后封顶不再变化。"""
    low = engine.calculate_intangible_amortization(orig, life, m)
    high = engine.calculate_intangible_amortization(orig, life, min(m + step, life + 1))
    assert low.accumulated_amortization <= high.accumulated_amortization

    capped_low = engine.calculate_intangible_amortization(orig, life, life)
    capped_high = engine.calculate_intangible_amortization(orig, life, life + step)
    assert capped_low.accumulated_amortization == capped_high.accumulated_amortization


@settings(max_examples=50, deadline=None)
@given(orig=original_cents.map(lambda c: Decimal(c) / 100), life=lives)
def test_zero_months_means_no_amortization(orig, life):
    """未摊销：累计为 0，净值等于原值。"""
    result = engine.calculate_intangible_amortization(orig, life, 0)
    assert result.accumulated_amortization == Decimal("0.00")
    assert result.net_value == orig
