"""期间工具：解析 period 字符串 和 生成幂等哈希"""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import date, datetime, timedelta
from typing import List, Tuple

from errors import BusinessError, ErrorCode

_PERIOD_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_QUARTER_PATTERN = re.compile(r"^(\d{4})-Q([1-4])$")
_YEAR_PATTERN = re.compile(r"^([1-9]\d{3})$")
_VAT_PERIOD_PATTERN = re.compile(r"^\d{4}-(Q[1-4]|0[1-9]|1[0-2])$")


def _validate_period(period: str) -> Tuple[int, int]:
    """校验 "YYYY-MM" 格式，返回 (year, month)；非法输入抛 VALIDATION_ERROR"""
    if not isinstance(period, str) or not _PERIOD_PATTERN.match(period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            
            data={**{"period": period}, "details": "period 必须为 YYYY-MM 格式（如 2026-06）",},
        )
    return int(period[:4]), int(period[-2:])


def validate_period(period: str) -> Tuple[int, int]:
    """公开的 YYYY-MM 校验入口，复用唯一日期规则。"""
    return _validate_period(period)


def parse_quarter(period: str) -> Tuple[int, int]:
    """校验 "YYYY-Qn" 格式，返回 (year, quarter)；非法输入抛 VALIDATION_ERROR"""
    if not isinstance(period, str) or not _QUARTER_PATTERN.match(period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={**{"period": period}, "details": "period 必须为 YYYY-Qn 格式（如 2026-Q3）",},
        )
    return int(period[:4]), int(period[-1])


def parse_period(period: str) -> Tuple[datetime, datetime]:
    """解析 "YYYY-MM" → (月初 00:00:00, 月末 23:59:59)"""
    year, month = _validate_period(period)
    _, last_day = monthrange(year, month)
    start_dt = datetime(year, month, 1, 0, 0, 0)
    end_dt = datetime(year, month, last_day, 23, 59, 59)
    return start_dt, end_dt


def period_end_date(period: str) -> date:
    """YYYY-MM → 该月最后一天"""
    year, month = _validate_period(period)
    last_day = monthrange(year, month)[1]
    return date(year, month, last_day)


def period_bounds(period: str) -> Tuple[date, date]:
    """YYYY-MM → (该月第一天, 该月最后一天)"""
    year, month = _validate_period(period)
    last_day = monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def parse_period_bounds(period: str) -> Tuple[date, date]:
    """解析 YYYY-MM / YYYY-Qn / YYYY 为闭区间起止日期，避免各模块自行切字符串。

    年度 YYYY 覆盖 1 月 1 日至 12 月 31 日（所得税年度汇算清缴属期）。
    """
    matched = _QUARTER_PATTERN.match(period or '')
    if matched:
        start, end_exclusive = quarter_bounds(int(matched.group(1)), int(matched.group(2)))
        return start.date(), (end_exclusive - timedelta(days=1)).date()
    annual = _YEAR_PATTERN.match(period or '')
    if annual:
        year = int(annual.group(1))
        return date(year, 1, 1), date(year, 12, 31)
    return period_bounds(period)


def tax_period_bounds(period: str | None) -> Tuple[date, date] | None:
    """缴款/申报属期（YYYY-MM / YYYY-Qn / YYYY）→ 闭区间日历范围；未知属期返回 None。

    归属用：属期查不出日历范围时不猜，返回 None 由调用方决定回落
    （如 report_evidence 缴款按凭证日归属）。
    """
    if not isinstance(period, str) or not period:
        return None
    try:
        return parse_period_bounds(period)
    except BusinessError:
        return None


def quarter_of_month(month: int) -> int:
    """返回月份所在季度（1..4）。"""
    return (month - 1) // 3 + 1


def month_period_to_quarter(period: str) -> str:
    """YYYY-MM → 所属季度 YYYY-Qn；年度属期 YYYY 原样返回（所得税年度快照对照用）。"""
    annual = _YEAR_PATTERN.match(period or '')
    if annual:
        return period
    year, month = _validate_period(period)
    return quarter_period(year, quarter_of_month(month))


def quarter_end_month(month: int) -> int:
    """返回该月所在季度末月份（1→3, 6→6, 12→12）"""
    return quarter_of_month(month) * 3


def quarter_bounds(year: int, quarter: int) -> Tuple[datetime, datetime]:
    """返回季度起止日期（左闭右开: [start, end_of_next_quarter)）"""
    start_month = (quarter - 1) * 3 + 1
    start = datetime(year, start_month, 1)
    if quarter == 4:
        end = datetime(year + 1, 1, 1)
    else:
        end = datetime(year, start_month + 3, 1)
    return start, end


def month_start(value: date) -> date:
    """返回所在月第一天。"""
    return date(value.year, value.month, 1)


def next_month_start(value: date) -> date:
    """返回下一个月第一天。"""
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def quarter_start(value: date) -> date:
    """返回所在季度第一天。"""
    return date(value.year, (value.month - 1) // 3 * 3 + 1, 1)


def next_quarter_start(value: date) -> date:
    """返回下一个季度第一天。"""
    start = quarter_start(value)
    month = start.month + 3
    return date(start.year + (month - 1) // 12, (month - 1) % 12 + 1, 1)


def quarter_start_date(year: int, quarter: int) -> date:
    """(年, 季度) → 该季度第一天。"""
    return quarter_bounds(year, quarter)[0].date()


def quarter_of_date(value: date) -> int:
    """date/datetime → 所在季度（1..4）。"""
    return quarter_of_month(value.month)


def quarter_start_of_date(value: date) -> date:
    """date/datetime → 所在季度第一天。"""
    return quarter_start_date(value.year, quarter_of_date(value))


def quarter_end_date(year: int, quarter: int) -> date:
    """(年, 季度) → 该季度最后一天（含）。"""
    return (quarter_bounds(year, quarter)[1] - timedelta(days=1)).date()


def quarter_month_periods(year: int, quarter: int) -> List[str]:
    """(年, 季度) → 季内三个月的 YYYY-MM 属期。"""
    start_month = quarter_start_date(year, quarter).month
    return [f"{year}-{m:02d}" for m in range(start_month, start_month + 3)]


def is_quarter_end_month(month: int) -> bool:
    """该月是否为所在季度的末月（3/6/9/12）。"""
    return month == quarter_end_month(month)


def month_period_of(value: date) -> str:
    """date/datetime → 所属月期 YYYY-MM。"""
    return f"{value.year}-{value.month:02d}"


def quarter_period(year: int, quarter: int) -> str:
    """(年, 季度) → 申报属期 YYYY-Qn。"""
    return f"{year}-Q{quarter}"


def quarter_period_of(value: date) -> str:
    """date/datetime → 所属季度申报属期 YYYY-Qn。"""
    return quarter_period(value.year, quarter_of_date(value))


def quarter_label(year: int, quarter: int) -> str:
    """(年, 季度) → 中文展示标签「YYYY年第N季度」。"""
    return f"{year}年第{quarter}季度"


def quarter_label_of(value: date) -> str:
    """date/datetime → 中文展示标签「YYYY年第N季度」。"""
    return quarter_label(value.year, quarter_of_date(value))


def vat_calendar_window(period: str) -> dict:
    """VAT 属期的日历窗口（左闭右开）；格式只决定日历范围，不判断身份。"""
    if not isinstance(period, str) or not _VAT_PERIOD_PATTERN.match(period):
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "申报属期必须为 YYYY-Qn 或 YYYY-MM，如 2026-Q2 / 2026-06"},
        )
    if "-Q" in period:
        start, end_exclusive = quarter_bounds(int(period[:4]), int(period[-1]))
        return {
            "is_quarter": True,
            "start": start.date(),
            "end_exclusive": end_exclusive.date(),
        }
    start, end = period_bounds(period)
    return {
        "is_quarter": False,
        "start": start,
        "end_exclusive": end + timedelta(days=1),
    }


def period_hash(period: str, tag: str) -> int:
    """确定性 63 位哈希，用于 source_id 幂等防御"""
    h = 0
    for c in f"{period}_{tag}":
        h = ((h << 5) - h) + ord(c)
        h &= 0x7FFFFFFFFFFFFFFF
    return h
