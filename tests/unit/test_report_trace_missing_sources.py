"""Report trace must never infer a missing period type or source."""
import pytest

from errors import BusinessError, ErrorCode
from services.report_fill import _source_refs
from services.report_trace import _previous_period, _report_type


@pytest.mark.parametrize("report_type,start,expected", [
    ("monthly", "2026-04-01", ("2026-03-01", "2026-03-31")),
    ("quarterly", "2026-04-01", ("2026-01-01", "2026-03-31")),
    ("annual", "2026-01-01", ("2025-01-01", "2025-12-31")),
])
def test_previous_period_requires_real_report_type(report_type, start, expected):
    assert _previous_period(report_type, start) == expected


@pytest.mark.parametrize("report", [{}, {"report_type": None}, {"report_type": ""}])
def test_missing_report_type_is_not_guessed(report):
    with pytest.raises(BusinessError) as exc:
        _report_type(report)
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert exc.value.data["field"] == "report_type"
    assert exc.value.data["field_label"] == "报表类型"


def test_unknown_report_type_is_not_treated_as_annual():
    with pytest.raises(BusinessError) as exc:
        _previous_period("unknown", "2026-01-01")
    assert exc.value.code == ErrorCode.REPORT_CONTRACT_INVALID


def test_missing_source_type_stays_an_unresolved_gap():
    links, gaps = _source_refs({"period_sources": [{"source_id": 7}]}, "period_amount")
    assert links == []
    assert len(gaps) == 1
    assert "未识别来源" in str(gaps[0])
    assert "account_move" not in str(gaps[0])
