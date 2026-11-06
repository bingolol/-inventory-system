"""累计折旧/摊销上限回归（红→绿）

会计约束：累计摊销不得超过原值；累计折旧不得超过原值×(1-残值率)。
小原值×短寿命时 HALF_UP 月额取整会叠加超出上限、净值转负
（原值 2.00、寿命 3 月 → 累计 2.01、净值 -0.01）。
"""
from decimal import Decimal

import pytest

from accounting_engine import AccountingEngine, AccountingError, AccountingErrorCode

_engine = AccountingEngine()


def _cap(original, salvage_rate=Decimal("0")):
    return original * (Decimal("1") - salvage_rate)


@pytest.mark.unit
class TestAccumulatedCap:

    def test_amortization_never_exceeds_original(self):
        """原值 2.00 / 寿命 3 月：累计封顶 2.00，净值不为负"""
        result = _engine.calculate_intangible_amortization(
            Decimal("2.00"), 3, 3)
        assert result.accumulated_amortization <= Decimal("2.00")
        assert result.accumulated_amortization == Decimal("2.00")
        assert result.net_value == Decimal("0.00")

    def test_amortization_cap_moves_to_last_period(self):
        """尾差归最后一期：前两期按 0.67，第三期补足到 2.00（0.66）"""
        first = _engine.calculate_intangible_amortization(Decimal("2.00"), 3, 1)
        second = _engine.calculate_intangible_amortization(Decimal("2.00"), 3, 2)
        last = _engine.calculate_intangible_amortization(Decimal("2.00"), 3, 3)
        assert first.accumulated_amortization == Decimal("0.67")
        assert second.accumulated_amortization == Decimal("1.34")
        assert last.accumulated_amortization == Decimal("2.00")
        assert last.net_value == Decimal("0.00")

    def test_straight_line_depreciation_never_exceeds_depreciable(self):
        """直线法残值 0：原值 2.00 / 寿命 3 月，累计封顶 2.00"""
        result = _engine.calculate_depreciation_straight_line(
            Decimal("2.00"), Decimal("0"), 3, 3)
        assert result.accumulated_depreciation == Decimal("2.00")
        assert result.net_value == Decimal("0.00")

    def test_straight_line_respects_salvage_cap(self):
        """直线法残值 5%：累计封顶 1.90，净值不低于残值 0.10"""
        result = _engine.calculate_depreciation_straight_line(
            Decimal("2.00"), Decimal("0.05"), 3, 3)
        assert result.accumulated_depreciation <= Decimal("1.90")
        assert result.net_value >= Decimal("0.10")

    def test_sum_of_years_short_life_does_not_crash(self):
        """寿命不足 12 月：年数总和法不得 DivisionByZero"""
        result = _engine.calculate_depreciation_sum_of_years(
            Decimal("2.00"), Decimal("0"), 3, 3)
        assert result.accumulated_depreciation <= Decimal("2.00")
        assert result.net_value >= Decimal("0.00")

    def test_sum_of_years_respects_salvage_cap(self):
        result = _engine.calculate_depreciation_sum_of_years(
            Decimal("60000"), Decimal("0.05"), 12, 12)
        assert result.accumulated_depreciation <= Decimal("57000.00")
        assert result.net_value >= Decimal("3000.00")

    @pytest.mark.parametrize("cents", [1, 2, 3, 5, 7, 11, 101, 199, 299])
    def test_amortization_sweep_never_exceeds(self, cents):
        """扫一遍小原值：任何寿命下累计都不超原值"""
        original = Decimal(cents) / 100
        for life in range(1, 25):
            for used in (life, life + 5):
                result = _engine.calculate_intangible_amortization(
                    original, life, used)
                assert result.accumulated_amortization <= original, \
                    f"原值 {original} 寿命 {life} 已用 {used} → {result.accumulated_amortization}"
                assert result.net_value >= Decimal("0")

    @pytest.mark.parametrize("cents", [1, 3, 7, 101])
    def test_straight_line_sweep_never_exceeds(self, cents):
        original = Decimal(cents) / 100
        for life in range(1, 25):
            result = _engine.calculate_depreciation_straight_line(
                original, Decimal("0"), life, life)
            assert result.accumulated_depreciation <= original
            assert result.net_value >= Decimal("0")
