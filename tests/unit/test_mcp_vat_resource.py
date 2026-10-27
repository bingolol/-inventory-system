"""MCP 增值税资源的小规模口径回归。"""

from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError
from policy.vat_facts import is_small_scale_at_or_above_threshold
from mcp_server.resources import _read_vat_policy


def test_small_scale_threshold_2025_inclusive():
    assert is_small_scale_at_or_above_threshold(Decimal("300000"), date(2025, 6, 1)) is False
    assert is_small_scale_at_or_above_threshold(Decimal("300000.01"), date(2025, 6, 1)) is True


def test_small_scale_threshold_2026_exclusive():
    assert is_small_scale_at_or_above_threshold(Decimal("299999.99"), date(2026, 6, 1)) is False
    assert is_small_scale_at_or_above_threshold(Decimal("300000"), date(2026, 6, 1)) is True


def test_small_scale_threshold_2022_unsupported():
    with pytest.raises(BusinessError):
        is_small_scale_at_or_above_threshold(Decimal("300000"), date(2022, 12, 31))


def test_vat_policy_note_uses_per_transaction_special_invoice_rule():
    note = _read_vat_policy({"ref_date": ["2026-10-27"]})["note"]
    assert "按被选择的交易/金额" in note
    assert "2023—2025年按当期有效政策" in note
    assert "2022年及以前按所属期版本" in note
    assert "专票始终" not in note
    assert "≤30 万" not in note


def test_vat_policy_exposes_period_and_boundary():
    policy_2025 = _read_vat_policy({"ref_date": ["2025-06-01"]})
    assert policy_2025["small_scale_policy_period"] == "2023-2025"
    assert policy_2025["small_scale_threshold_inclusive"] is True
    assert "含本数" in policy_2025["note"]
    assert policy_2025["small_scale_official_urls"]

    policy_2026 = _read_vat_policy({"ref_date": ["2026-06-01"]})
    assert policy_2026["small_scale_policy_period"] == "2026-2027"
    assert policy_2026["small_scale_threshold_inclusive"] is False
    assert "正好达到" in policy_2026["note"]
