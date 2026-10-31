"""utils/period 单元测试 — period 格式校验（非法输入抛 BusinessError 而非原始 ValueError）"""
from datetime import date, datetime

import pytest

from errors import BusinessError
from models_finance import AccountMove
from utils.period import parse_period, parse_period_bounds, period_bounds, period_end_date, period_hash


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


# ── 自 test_audit_fixes.py 拆分（#120 S-1）──
# 闰年 2 月边界已由上方 test_feb_leap_year/test_feb_non_leap_year 覆盖，不重复搬入。

class TestFix3PeriodHash:
    """验证哈希空间扩展到 63 位"""

    def test_hash_within_63bit_range(self):
        """哈希值应在 63 位范围内（< 2^63）"""
        h = period_hash("2026-06", "income")
        assert h < 2**63
        assert h >= 0

    def test_hash_deterministic(self):
        """相同输入应产生相同哈希"""
        h1 = period_hash("2026-06", "surcharge")
        h2 = period_hash("2026-06", "surcharge")
        assert h1 == h2

    def test_different_tags_different_hash(self):
        """不同 tag 应产生不同哈希"""
        h1 = period_hash("2026-06", "income")
        h2 = period_hash("2026-06", "surcharge")
        assert h1 != h2

    def test_different_periods_different_hash(self):
        """不同期间应产生不同哈希"""
        h1 = period_hash("2026-06", "income")
        h2 = period_hash("2026-05", "income")
        assert h1 != h2


class TestRegression2NoOffByOne:
    """回归：AccountMove.date 列类型应为 Date（#2 off-by-one 防误改）"""

    def test_account_move_date_is_date_type(self):
        from sqlalchemy import Date as SQLDate
        col = AccountMove.__table__.c.date_l1
        assert isinstance(col.type, SQLDate)
