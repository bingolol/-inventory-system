"""无形资产年限平均法摊销性质（hypothesis property 试点）

钉引擎文档声明的公式不变量，不是具体数值：
- 月摊销额 = round2(原值 ÷ 寿命)
- 累计 = min(round2(月摊销 × min(已用, 寿命)), 原值)：会计上限优先于公式，
  计满寿命时尾差归最后一期，累计恰为原值
- 已用月数超寿命后累计封顶不再增长；累计随月数单调不减
- 净值 = 原值 - 累计（精确），且不为负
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
    cap = _round2(orig)
    expected = cap if actual >= life else min(_round2(monthly * Decimal(actual)), cap)
    assert result.monthly_amortization == monthly
    assert result.accumulated_amortization == expected
    assert result.net_value == orig - result.accumulated_amortization
    assert result.accumulated_amortization <= cap
    assert result.net_value >= Decimal("0")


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
