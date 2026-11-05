"""公式池差异测试（differential）——legacy 直算式与池内具名函数逐字段对拍。

切换标准（原报告阶段 4b）：同一批入参分别喂「改造前的手写算式」与「池内唯一实现」，
逐字段相等才准切换。本文件里的 legacy 表达式是被替换掉的写法的原样副本，
只作对拍基准，不作为生产实现。

对拍分档：
  A 引擎手写精度（cost_engine 三处）→ utils.price.quantize / quantize_to
  B 展示层减法（含税-税额、两个已算好的金额相减）→ utils.price.minus / without_tax_from
"""
from decimal import Decimal, ROUND_HALF_UP

import pytest

from cost_engine import straight_line_depreciation, weighted_average
from utils.price import minus, quantum, quantize, quantize_to, without_tax_from

Q2_LITERAL = Decimal("0.01")

MONEY_GRID = [
    Decimal("0"),
    Decimal("0.005"),
    Decimal("0.015"),
    Decimal("0.125"),
    Decimal("1"),
    Decimal("33.33"),
    Decimal("99.995"),
    Decimal("1234.5678"),
    Decimal("1000000.005"),
    Decimal("-0.015"),
]
QTY_GRID = [Decimal("1"), Decimal("2"), Decimal("3"), Decimal("7"), Decimal("12"), Decimal("97")]
PRECISION_GRID = [2, 3, 6, 8]


def legacy_weighted_average(total_qty, total_value, precision):
    """改造前 cost_engine 的原样写法（自拼量子字符串）。"""
    if total_qty <= 0:
        return Decimal("0")
    return (total_value / total_qty).quantize(
        Decimal("0." + "0" * (precision - 1) + "1"), rounding=ROUND_HALF_UP)


def legacy_straight_line_depreciation(original, useful_life, accumulated, salvage_rate):
    """改造前 cost_engine 的原样写法（手写 Decimal("0.01") 量子）。"""
    if useful_life <= 0:
        return Decimal("0")
    depreciable = (original * (Decimal("1") - salvage_rate)).quantize(
        Q2_LITERAL, rounding=ROUND_HALF_UP)
    monthly = (depreciable / useful_life).quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)
    remaining = depreciable - accumulated
    if remaining <= 0:
        return Decimal("0")
    return min(monthly, remaining)


def legacy_quantize_money(value):
    """改造前展示层/引擎手写金额量化的原样写法。"""
    return value.quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)


def legacy_minus(left, right):
    """改造前展示层手写的「两金额相减 + 量化」。"""
    return (left - right).quantize(Q2_LITERAL, rounding=ROUND_HALF_UP)


class TestEnginePrecisionPool:
    """A 档：加权平均成本——量子在池内生成，逐入参对拍。"""

    @pytest.mark.parametrize("precision", PRECISION_GRID)
    @pytest.mark.parametrize("qty", QTY_GRID)
    @pytest.mark.parametrize("value", MONEY_GRID)
    def test_weighted_average_matches_legacy(self, qty, value, precision):
        assert weighted_average(qty, value, precision) == legacy_weighted_average(
            qty, value, precision)

    @pytest.mark.parametrize("qty", [Decimal("0"), Decimal("-5")])
    def test_weighted_average_non_positive_qty_matches_legacy(self, qty):
        value = Decimal("100")
        assert weighted_average(qty, value) == legacy_weighted_average(qty, value, 6)

    def test_quantum_pool_matches_literal_for_reachable_digits(self):
        """量子生成对拍：生产可达位数（>=1）与手写字符串量子逐位相等。"""
        for digits in PRECISION_GRID + [1]:
            assert quantum(digits) == Decimal("0." + "0" * (digits - 1) + "1")

    def test_quantum_pool_fixes_degenerate_string_shape(self):
        """digits=0 时手写字符串量子会拼出 0.1（错量子）；池内按 10^-n 生成得 1。

        生产无 digits=0 调用点，此处钉住池口径，防止后续用字符串拼接替代。
        """
        assert quantum(0) == Decimal("1")
        assert quantize_to(Decimal("2.6"), 0) == Decimal("3")

    @pytest.mark.parametrize("original", MONEY_GRID)
    @pytest.mark.parametrize("useful_life,accumulated", [
        (1, Decimal("0")), (12, Decimal("0.01")), (60, Decimal("11300")),
        (60, Decimal("11400")), (24, Decimal("999999.99")),
    ])
    @pytest.mark.parametrize("salvage_rate", [Decimal("0"), Decimal("0.05"), Decimal("0.135")])
    def test_straight_line_matches_legacy(self, original, useful_life, accumulated, salvage_rate):
        assert straight_line_depreciation(original, useful_life, accumulated, salvage_rate) == \
            legacy_straight_line_depreciation(original, useful_life, accumulated, salvage_rate)

    def test_zero_useful_life_matches_legacy(self):
        got = legacy_straight_line_depreciation(Decimal("12000"), 0, Decimal("0"), Decimal("0.05"))
        assert straight_line_depreciation(Decimal("12000"), 0, Decimal("0"), Decimal("0.05")) == got


class TestSubtractionPool:
    """B 档：减法唯一实现——含税-税额 与 通用两金额相减逐入参对拍。"""

    @pytest.mark.parametrize("right", MONEY_GRID)
    @pytest.mark.parametrize("left", MONEY_GRID)
    def test_minus_matches_legacy(self, left, right):
        assert minus(left, right) == legacy_minus(left, right)

    @pytest.mark.parametrize("right", MONEY_GRID)
    @pytest.mark.parametrize("left", MONEY_GRID)
    def test_without_tax_from_matches_legacy(self, left, right):
        """BR-27 路径：含税-税额 的手写形态与池内实现等价。"""
        assert without_tax_from(left, right) == legacy_minus(left, right)

    def test_minus_accepts_float_and_str_inputs(self):
        """池内 _d() 统一 Decimal 化：与改造前显式 _d()/Decimal(str()) 形态同值。"""
        assert minus(100, "0.005") == legacy_minus(Decimal("100"), Decimal("0.005"))

    def test_quantize_matches_legacy_money_shape(self):
        for value in MONEY_GRID:
            assert quantize(value) == legacy_quantize_money(value)
