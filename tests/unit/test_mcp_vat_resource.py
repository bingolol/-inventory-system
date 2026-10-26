"""MCP 增值税资源的小规模口径回归。"""

from decimal import Decimal

import pytest

from mcp_server.resources import _is_below_vat_threshold, _read_vat_policy


def test_small_scale_threshold_2025_inclusive():
    threshold = Decimal("300000")
    assert _is_below_vat_threshold(Decimal("300000"), threshold, 2025) is True
    assert _is_below_vat_threshold(Decimal("300000.01"), threshold, 2025) is False


def test_small_scale_threshold_2026_exclusive():
    threshold = Decimal("300000")
    assert _is_below_vat_threshold(Decimal("299999.99"), threshold, 2026) is True
    assert _is_below_vat_threshold(Decimal("300000"), threshold, 2026) is False


def test_small_scale_threshold_2022_unsupported():
    with pytest.raises(ValueError):
        _is_below_vat_threshold(Decimal("300000"), Decimal("300000"), 2022)


def test_vat_policy_note_uses_per_transaction_special_invoice_rule():
    note = _read_vat_policy({"ref_date": ["2026-10-27"]})["note"]
    assert "按被选择的交易/金额" in note
    assert "2023—2025年按当期有效政策" in note
    assert "2022年及以前按所属期版本" in note
    assert "专票始终" not in note
    assert "≤30 万" not in note
