"""#196 附加税政策按所属期取，不按"今天"取

复算历史季度时，若按今天取政策：减半有效期（至 2027-12-31）一过，
当期明明享受减半也会被算没；本组用例钉住三条口径——
所属期在窗口内仍减半、所属期在窗口外显式报错、当期现网数值不变。
"""
from datetime import date
from decimal import Decimal

import pytest

from accounting_guide.tax_modules import build_module_surcharge
from policy import surcharge_facts
from policy.surcharge_facts import SURCHARGE_HALVING_FACTOR
from policy.vat_facts import PolicyExpiredError


class _FrozenDate(date):
    """把 policy.surcharge_facts 里的"今天"冻结到减半已失效之后。"""

    @classmethod
    def today(cls):
        return cls(2028, 1, 1)


@pytest.fixture
def clock_after_halving(monkeypatch):
    monkeypatch.setattr(surcharge_facts, "date", _FrozenDate)


def test_recompute_2026_period_keeps_halving_after_expiry(clock_after_halving):
    """2028 时钟下复算 2026 属期：减半按所属期仍生效，12% 减半为 6%"""
    result = build_module_surcharge(1_000_000.0, True, "city", ref_date=date(2026, 12, 31))

    assert result["total"] == pytest.approx(60000.0)
    assert result["effective_rate"] == "6.0%"
    assert sum(Decimal(str(item["amount"])) for item in result["breakdown"]) == Decimal("60000.00")


def test_period_outside_halving_window_raises_explicitly(clock_after_halving):
    """属期在减半窗口外却声明享受减半 → 显式报错，不得静默按全额算"""
    with pytest.raises(PolicyExpiredError) as exc:
        build_module_surcharge(1_000_000.0, True, "city", ref_date=date(2028, 3, 31))

    assert exc.value.fact_name == "SURCHARGE_HALVING_FACTOR"
    assert exc.value.effective_to == SURCHARGE_HALVING_FACTOR.effective_to
    assert exc.value.data["ref_date"] == "2028-03-31"


def test_missing_ref_date_falls_back_to_today_clock(clock_after_halving):
    """不传所属期才按今天取：今天已过窗口 → 同样显式报错，不静默全额"""
    with pytest.raises(PolicyExpiredError):
        build_module_surcharge(1_000_000.0, True, "city")


def test_current_period_amounts_unchanged():
    """2026 现网行为不变：减半 6 万（6%），全额 12 万（12%）"""
    halved = build_module_surcharge(1_000_000.0, True, "city", ref_date=date(2026, 6, 30))
    full = build_module_surcharge(1_000_000.0, False, "city", ref_date=date(2026, 6, 30))

    assert halved["total"] == pytest.approx(60000.0)
    assert full["total"] == pytest.approx(120000.0)
    assert full["effective_rate"] == "12.0%"
