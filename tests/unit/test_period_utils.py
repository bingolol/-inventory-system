"""utils/period 单元测试 — period 格式校验（非法输入抛 BusinessError 而非原始 ValueError）"""
from datetime import date, datetime, timedelta

import pytest

from errors import BusinessError
from models_finance import AccountMove
from utils.period import (
    is_quarter_end_month,
    month_period_of,
    month_period_to_quarter,
    next_quarter_start,
    parse_period,
    parse_period_bounds,
    parse_quarter,
    period_bounds,
    period_end_date,
    period_hash,
    quarter_bounds,
    quarter_end_date,
    quarter_label,
    quarter_label_of,
    quarter_month_periods,
    quarter_of_date,
    quarter_of_month,
    quarter_period,
    quarter_period_of,
    quarter_start,
    quarter_start_date,
    quarter_start_of_date,
)


class TestParsePeriodValid:
    def test_normal(self):
        start, end = parse_period("2026-06")
        assert start == datetime(2026, 6, 1, 0, 0, 0)
        assert end == datetime(2026, 6, 30, 23, 59, 59)

    @pytest.mark.parametrize("period, expected_day", [
        pytest.param("2028-02", 29, id="闰年2月"),
        pytest.param("2027-02", 28, id="平年2月"),
    ])
    def test_feb_last_day(self, period, expected_day):
        """2 月月末按闰年规则取 28/29 日。"""
        _, end = parse_period(period)
        assert end.day == expected_day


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


class TestQuarterBounds:
    """季度序号与季初/季末日期（#152 收归真相源）"""

    @pytest.mark.parametrize("month,expected", [
        (1, 1), (2, 1), (3, 1), (4, 2), (6, 2), (7, 3), (9, 3), (10, 4), (12, 4),
    ])
    def test_quarter_of_month(self, month, expected):
        assert quarter_of_month(month) == expected

    @pytest.mark.parametrize("year, quarter, expected", [
        pytest.param(2026, 1, date(2026, 1, 1), id="2026-Q1"),
        pytest.param(2026, 2, date(2026, 4, 1), id="2026-Q2"),
        pytest.param(2026, 3, date(2026, 7, 1), id="2026-Q3"),
        pytest.param(2026, 4, date(2026, 10, 1), id="2026-Q4"),
        pytest.param(2028, 1, date(2028, 1, 1), id="2028-Q1"),
    ])
    def test_quarter_start_date(self, year, quarter, expected):
        """季初日期：Q1 起点恒为 1 月 1 日，与闰年无关（2028 那行钉住这点）。"""
        assert quarter_start_date(year, quarter) == expected

    @pytest.mark.parametrize("quarter,expected", [
        (1, date(2026, 3, 31)), (2, date(2026, 6, 30)),
        (3, date(2026, 9, 30)), (4, date(2026, 12, 31)),
    ])
    def test_quarter_end_date(self, quarter, expected):
        assert quarter_end_date(2026, quarter) == expected

    def test_quarter_bounds_start_end_agree(self):
        for quarter in (1, 2, 3, 4):
            start, end_exclusive = quarter_bounds(2026, quarter)
            assert start.date() == quarter_start_date(2026, quarter)
            assert (end_exclusive - timedelta(days=1)).date() == quarter_end_date(2026, quarter)

    @pytest.mark.parametrize("month,expected", [
        (3, True), (6, True), (9, True), (12, True),
        (1, False), (2, False), (4, False), (11, False),
    ])
    def test_is_quarter_end_month(self, month, expected):
        assert is_quarter_end_month(month) is expected

    def test_quarter_of_date(self):
        assert quarter_of_date(date(2026, 2, 28)) == 1
        assert quarter_of_date(datetime(2026, 12, 31, 23, 59, 59)) == 4

    def test_quarter_start_of_date_matches_helper(self):
        assert quarter_start_of_date(date(2026, 11, 17)) == quarter_start(date(2026, 11, 17))

    def test_next_quarter_start_after_q4_crosses_year(self):
        assert next_quarter_start(date(2026, 12, 1)) == date(2027, 1, 1)

    @pytest.mark.parametrize("quarter,expected", [
        (1, ["2026-01", "2026-02", "2026-03"]),
        (2, ["2026-04", "2026-05", "2026-06"]),
        (3, ["2026-07", "2026-08", "2026-09"]),
        (4, ["2026-10", "2026-11", "2026-12"]),
    ])
    def test_quarter_month_periods(self, quarter, expected):
        assert quarter_month_periods(2026, quarter) == expected

    def test_quarter_month_periods_leap_february(self):
        assert "2028-02" in quarter_month_periods(2028, 1)


class TestQuarterPeriodParsing:
    """YYYY-Qn 解析"""

    def test_parse_quarter(self):
        assert parse_quarter("2026-Q4") == (2026, 4)

    @pytest.mark.parametrize("bad", [
        "", "2026-4", "2026-Q", "2026-Q0", "2026-Q5", "2026-q1", "26-Q1",
        "2026-Q13", "2026-06", "abc", None,
    ])
    def test_parse_quarter_invalid_raises(self, bad):
        with pytest.raises(BusinessError) as exc_info:
            parse_quarter(bad)
        assert "YYYY-Qn" in str(exc_info.value.message)

    def test_parse_quarter_error_carries_input(self):
        with pytest.raises(BusinessError) as exc_info:
            parse_quarter("2026-Q9")
        assert exc_info.value.data.get("period") == "2026-Q9"


class TestQuarterLabels:
    """季度标签两种展示形态互译（#152）"""

    @pytest.mark.parametrize("quarter,expected", [
        (1, "2026-Q1"), (2, "2026-Q2"), (3, "2026-Q3"), (4, "2026-Q4"),
    ])
    def test_quarter_period(self, quarter, expected):
        assert quarter_period(2026, quarter) == expected

    @pytest.mark.parametrize("value,expected", [
        (date(2026, 1, 1), "2026-Q1"), (date(2026, 3, 31), "2026-Q1"),
        (date(2026, 4, 1), "2026-Q2"), (date(2026, 6, 30), "2026-Q2"),
        (date(2026, 7, 1), "2026-Q3"), (date(2026, 9, 30), "2026-Q3"),
        (date(2026, 10, 1), "2026-Q4"), (date(2026, 12, 31), "2026-Q4"),
        (datetime(2028, 2, 29, 12, 0, 0), "2028-Q1"),
    ])
    def test_quarter_period_of(self, value, expected):
        assert quarter_period_of(value) == expected

    @pytest.mark.parametrize("quarter,expected", [
        (1, "2026年第1季度"), (2, "2026年第2季度"),
        (3, "2026年第3季度"), (4, "2026年第4季度"),
    ])
    def test_quarter_label(self, quarter, expected):
        assert quarter_label(2026, quarter) == expected

    def test_quarter_label_of(self):
        assert quarter_label_of(date(2026, 11, 30)) == "2026年第4季度"
        assert quarter_label_of(datetime(2026, 12, 31, 23, 59, 59)) == "2026年第4季度"

    @pytest.mark.parametrize("quarter", [1, 2, 3, 4])
    def test_two_label_forms_carry_same_quarter_number(self, quarter):
        """YYYY-Qn 与「YYYY年第N季度」必须来自同一个季度序号"""
        period_str = quarter_period(2026, quarter)
        assert quarter_label(2026, int(period_str[-1])) == f"2026年第{quarter}季度"

    def test_period_of_and_to_quarter_agree(self):
        assert month_period_to_quarter("2026-12") == quarter_period_of(date(2026, 12, 15))

    def test_next_year_quarter_after_december(self):
        """12 月落在当年 Q4，次年 1 月才进 Q1"""
        assert quarter_period_of(date(2026, 12, 31)) == "2026-Q4"
        assert quarter_period_of(date(2027, 1, 1)) == "2027-Q1"


class TestMonthPeriodFormat:
    """date/datetime → YYYY-MM"""

    def test_month_period_of_date(self):
        assert month_period_of(date(2026, 6, 30)) == "2026-06"

    def test_month_period_of_pads_single_digit_month(self):
        assert month_period_of(date(2026, 1, 1)) == "2026-01"
        assert month_period_of(date(2026, 9, 5)) == "2026-09"

    def test_month_period_of_datetime(self):
        assert month_period_of(datetime(2026, 12, 31, 23, 59, 59)) == "2026-12"


# ── 自 test_audit_fixes.py 拆分（#120 S-1）──
# 闰年 2 月边界已由上方 test_feb_leap_year/test_feb_non_leap_year 覆盖，不重复搬入。

class TestFix3PeriodHash:
    """验证哈希空间扩展到 63 位"""

    def test_hash_within_63bit_range(self):
        """哈希值应在 63 位范围内（< 2^63）"""
        h = period_hash("2026-06", "income")
        assert h < 2**63
        assert h >= 0

    @pytest.mark.parametrize(
        "args_a,args_b,expect_equal",
        [
            (("2026-06", "surcharge"), ("2026-06", "surcharge"), True),
            (("2026-06", "income"), ("2026-06", "surcharge"), False),
            (("2026-06", "income"), ("2026-05", "income"), False),
        ],
        ids=["同输入同哈希", "不同tag不同哈希", "不同期间不同哈希"],
    )
    def test_period_hash_pairwise(self, args_a, args_b, expect_equal):
        """成对性质：同输入必同哈希，换 tag 或换期间必不同哈希"""
        h1, h2 = period_hash(*args_a), period_hash(*args_b)
        assert (h1 == h2) is expect_equal


class TestRegression2NoOffByOne:
    """回归：AccountMove.date 列类型应为 Date（#2 off-by-one 防误改）"""

    def test_account_move_date_is_date_type(self):
        from sqlalchemy import Date as SQLDate
        col = AccountMove.__table__.c.date_l1
        assert isinstance(col.type, SQLDate)
