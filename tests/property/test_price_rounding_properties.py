"""utils.price 舍入性质（hypothesis property 试点）

钉的不是具体数值而是不变量：quantize 幂等与单调、价税分离可精确复原、
含税合成与反算互逆、税额与行金额恒为两位小数。随机样本由 hypothesis
生成，单条性质覆盖的输入空间等价于成百条边界值用例。
金额以「分」为原子生成（整数 cents / 100），避免浮点进入构造链。
"""
from decimal import Decimal

from hypothesis import given, settings, strategies as st

from utils.price import (
    line_amount_from,
    quantize,
    split_amounts,
    tax_from_rate,
    with_tax_from,
    without_tax_from,
)

cents = st.integers(min_value=0, max_value=10**9)
signed_cents = st.integers(min_value=-10**9, max_value=10**9)
# 业务税率全集 + 任意 4 位小数比率（覆盖非标税率也不越界）
rates = st.one_of(
    st.sampled_from([Decimal("0"), Decimal("0.01"), Decimal("0.03"), Decimal("0.05"),
                     Decimal("0.06"), Decimal("0.09"), Decimal("0.13"), Decimal("0.20")]),
    st.decimals(min_value=0, max_value=1, places=4),
)


def amount(c):
    return Decimal(c) / 100


@settings(max_examples=100, deadline=None)
@given(x=signed_cents.map(amount))
def test_quantize_is_idempotent_and_two_decimal(x):
    q1 = quantize(x)
    assert quantize(q1) == q1
    assert q1.as_tuple().exponent == -2


@settings(max_examples=100, deadline=None)
@given(a=signed_cents.map(amount), b=signed_cents.map(amount))
def test_quantize_is_monotonic(a, b):
    low, high = min(a, b), max(a, b)
    assert quantize(low) <= quantize(high)


@settings(max_examples=200, deadline=None)
@given(a=cents.map(amount), r=rates)
def test_split_amounts_recombines_exactly(a, r):
    """价税分离的核心恒等式：不含税 + 税额 == 含税（精确，无容差）。"""
    without_tax, tax_amount = split_amounts(a, r)
    assert without_tax + tax_amount == a
    assert without_tax >= 0
    assert tax_amount >= 0
    assert without_tax <= a


@settings(max_examples=200, deadline=None)
@given(w=cents.map(amount), t=cents.map(amount))
def test_with_tax_roundtrip(w, t):
    """合成再反算复原原值：without(with_with_tax(w, t), t) == w。"""
    assert without_tax_from(with_tax_from(w, t), t) == w


@settings(max_examples=100, deadline=None)
@given(q=st.integers(min_value=0, max_value=10**6),
       p=cents.map(amount),
       r=rates)
def test_multiplication_entries_are_two_decimal(q, p, r):
    """数量×单价 与 金额×税率 两个乘法入口恒为两位小数。"""
    assert line_amount_from(q, p).as_tuple().exponent == -2
    assert tax_from_rate(p, r).as_tuple().exponent == -2
