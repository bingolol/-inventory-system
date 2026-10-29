"""utils/period 单元测试 — period 格式校验（非法输入抛 BusinessError 而非原始 ValueError）"""
from datetime import date, datetime

import pytest

from errors import BusinessError
from utils.period import parse_period, parse_period_bounds, period_bounds, period_end_date


class TestParsePeriodValid:
    def test_normal(self):
        start, end = parse_period("2026-06")
        assert start == datetime(2026, 6, 1, 0, 0, 0)
        assert end == datetime(2026, 6, 30, 23, 59, 59)

    def test_feb_leap_year(self):
        _, end = parse_period("2028-02")
        assert end.day == 29

    def test_feb_non_leap_year(self):
        _, end = parse_period("2027-02")
        assert end.day == 28


class TestParsePeriodInvalid:
    @pytest.mark.parametrize("bad", [
        "abc", "", "2026", "2026-1", "2026-13", "2026-00", "26-01",
        "2026/06", "2026-06-01", "abcd-ef", "2026-", "-06",
    ])
    def test_bad_format_raises_business_error(self, bad):
        with pytest.raises(BusinessError) as exc_info:
            parse_period(bad)
        assert "YYYY-MM" in str(exc_info.value.message)

    def test_error_carries_input(self):
        with pytest.raises(BusinessError) as exc_info:
            period_end_date("abc")
        assert exc_info.value.data.get("period") == "abc"

    def test_period_bounds_invalid(self):
        with pytest.raises(BusinessError):
            period_bounds("2026-99")


class TestPeriodHelpersValid:
    def test_period_end_date(self):
        assert period_end_date("2026-06") == date(2026, 6, 30)

    def test_period_bounds(self):
        assert period_bounds("2026-06") == (date(2026, 6, 1), date(2026, 6, 30))

    def test_parse_period_bounds_month(self):
        assert parse_period_bounds("2026-06") == (date(2026, 6, 1), date(2026, 6, 30))

    def test_parse_period_bounds_quarter(self):
        assert parse_period_bounds("2026-Q3") == (date(2026, 7, 1), date(2026, 9, 30))

    def test_parse_period_bounds_year_end_quarter(self):
        assert parse_period_bounds("2026-Q4") == (date(2026, 10, 1), date(2026, 12, 31))

    def test_parse_period_bounds_invalid(self):
        with pytest.raises(BusinessError):
            parse_period_bounds("2026-Q5")
