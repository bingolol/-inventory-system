"""Issue #40 — 小规模增值税政策分段、起征点边界与专票 1%/3% 回归。

政策依据：
- 2023—2025：财政部 税务总局公告2023年第1号、2023年第19号；
  国家税务总局公告2023年第1号（季度销售额未超过30万元）。
- 2026—2027：《增值税法》第二十三、二十七条；
  财政部 税务总局公告2026年第10号；国家税务总局公告2026年第4号。
"""
from datetime import date
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from policy.entity_profile import EntityProfile
from policy.policy_engine import calculate_vat
from policy.surcharge_facts import is_edu_surcharge_exempt
from policy.vat_facts import (
    PolicyExpiredError,
    SMALL_SCALE_VAT_POLICY_2023_2025,
    SMALL_SCALE_VAT_POLICY_2026_2027,
    VAT_SMALL_SCALE_REDUCED_RATE_2023_2025,
    VAT_SMALL_SCALE_REDUCED_RATE_2026_2027,
    describe_small_scale_vat_policy,
    is_small_scale_at_or_above_threshold,
    load_vat_facts,
    resolve_small_scale_vat_policy,
)


def _small_scale_profile() -> EntityProfile:
    return EntityProfile(
        vat_type="small_scale", income_type="small_micro",
        surcharge_halved_l3=True, effective_date=date(2026, 1, 1),
    )


def _calc(total, ref_date, **kwargs):
    return calculate_vat(_small_scale_profile(), Decimal(total), ref_date=ref_date, **kwargs)


class TestThresholdBoundary:
    @pytest.mark.parametrize("total, at_or_above, payable", [
        ("299999.99", False, "0.00"),
        ("300000", False, "0.00"),       # 2023—2025 含本数
        ("300000.01", True, "3000.00"),
    ])
    def test_2025_boundary_inclusive(self, total, at_or_above, payable):
        result = _calc(total, date(2025, 12, 31))
        assert result.policy_period == "2023-2025"
        assert result.threshold_inclusive is True
        assert result.is_at_or_above_threshold is at_or_above
        assert result.tax_payable == Decimal(payable)

    @pytest.mark.parametrize("total, at_or_above, payable", [
        ("299999.99", False, "0.00"),
        ("300000", True, "3000.00"),      # 2026 正好 30 万属于达到起征点
        ("300000.01", True, "3000.00"),
    ])
    def test_2026_boundary_exclusive(self, total, at_or_above, payable):
        result = _calc(total, date(2026, 1, 1))
        assert result.policy_period == "2026-2027"
        assert result.threshold_inclusive is False
        assert result.is_at_or_above_threshold is at_or_above
        assert result.tax_payable == Decimal(payable)

    def test_unified_threshold_function(self):
        assert is_small_scale_at_or_above_threshold(Decimal("300000"), date(2025, 6, 1)) is False
        assert is_small_scale_at_or_above_threshold(Decimal("300000.01"), date(2025, 6, 1)) is True
        assert is_small_scale_at_or_above_threshold(Decimal("299999.99"), date(2026, 6, 1)) is False
        assert is_small_scale_at_or_above_threshold(Decimal("300000"), date(2026, 6, 1)) is True
        assert resolve_small_scale_vat_policy(date(2025, 12, 31)).key == "2023-2025"
        assert resolve_small_scale_vat_policy(date(2026, 1, 1)).key == "2026-2027"

    def test_2022_and_earlier_explicit_error(self):
        with pytest.raises(BusinessError) as failure:
            _calc("1000", date(2022, 12, 31))
        assert "2022 年及以前" in str(failure.value)
        assert failure.value.code is ErrorCode.VAT_POLICY_PERIOD_UNSUPPORTED

    def test_2028_policy_expired_is_structured(self):
        with pytest.raises(PolicyExpiredError) as failure:
            resolve_small_scale_vat_policy(date(2028, 1, 1))
        assert isinstance(failure.value, BusinessError)
        assert failure.value.code is ErrorCode.VAT_POLICY_EXPIRED

    def test_policy_facts_are_periodized(self):
        assert "含本数" in SMALL_SCALE_VAT_POLICY_2023_2025.note
        assert "正好30万元全额计税" in SMALL_SCALE_VAT_POLICY_2026_2027.note
        assert "2023年第19号" in VAT_SMALL_SCALE_REDUCED_RATE_2023_2025.legal_basis
        assert "2026年第10号" in VAT_SMALL_SCALE_REDUCED_RATE_2026_2027.legal_basis
        facts_2025 = load_vat_facts(date(2025, 6, 1))
        facts_2026 = load_vat_facts(date(2026, 6, 1))
        assert "2023年第19号" in facts_2025.legal_rates["0.01"].legal_basis
        assert "2026年第10号" in facts_2026.legal_rates["0.01"].legal_basis

    def test_policy_description_contains_boundary_rule(self):
        assert "含本数" in describe_small_scale_vat_policy(date(2025, 6, 1))
        assert "正好达到" in describe_small_scale_vat_policy(date(2026, 6, 1))

    def test_edu_surcharge_300k_remains_exempt(self):
        """教育费附加适用财税〔2016〕12号“不超过30万元”，与2026年增值税起征点不同。"""
        assert is_edu_surcharge_exempt(Decimal("300000")) is True
        assert is_edu_surcharge_exempt(Decimal("300000.01")) is False


class TestSpecialInvoiceChoice:
    def test_under_threshold_partial_waiver_other_ordinary_exempt(self):
        result = _calc(
            "120000", date(2026, 6, 30),
            ordinary_revenue=Decimal("100000"),
            special_revenue_1pct=Decimal("10000"),
            special_revenue_3pct=Decimal("10000"),
        )
        assert result.ordinary_exempt is True
        assert result.ordinary_tax == Decimal("0.00")
        assert result.special_tax_1pct == Decimal("100.00")
        assert result.special_tax_3pct == Decimal("300.00")
        assert result.tax_payable == Decimal("400.00")

    def test_at_or_above_threshold_all_sales_taxed(self):
        result = _calc(
            "300000", date(2026, 6, 30),
            ordinary_revenue=Decimal("280000"),
            special_revenue_1pct=Decimal("10000"),
            special_revenue_3pct=Decimal("10000"),
        )
        assert result.is_at_or_above_threshold is True
        assert result.ordinary_exempt is False
        assert result.ordinary_tax == Decimal("2800.00")
        assert result.tax_payable == Decimal("3200.00")

    def test_special_invoice_pushes_quarter_over_threshold(self):
        result = _calc(
            "300000", date(2026, 6, 30),
            ordinary_revenue=Decimal("250000"),
            special_revenue_3pct=Decimal("50000"),
        )
        assert result.is_at_or_above_threshold is True
        assert result.ordinary_tax == Decimal("2500.00")
        assert result.special_tax_3pct == Decimal("1500.00")
        assert result.tax_payable == Decimal("4000.00")

    def test_2025_special_3pct_under_threshold(self):
        result = _calc(
            "110000", date(2025, 12, 31),
            ordinary_revenue=Decimal("100000"),
            special_revenue_3pct=Decimal("10000"),
        )
        assert result.is_at_or_above_threshold is False
        assert result.ordinary_tax == Decimal("0.00")
        assert result.special_tax_3pct == Decimal("300.00")
        assert result.tax_payable == Decimal("300.00")

    def test_legacy_call_without_splits_treats_total_as_ordinary(self):
        result = _calc("100000", date(2026, 6, 30))
        assert result.ordinary_exempt is True
        assert result.tax_payable == Decimal("0.00")
        assert "免征增值税" in result.reduction_item

    def test_split_total_must_match_total(self):
        with pytest.raises(BusinessError) as failure:
            _calc(
                "100000", date(2026, 6, 30),
                ordinary_revenue=Decimal("90000"),
            )
        assert "拆分合计" in str(failure.value)
        assert failure.value.code is ErrorCode.VAT_SALES_SPLIT_MISMATCH


class TestGeneralTaxpayerRegression:
    def test_general_path_unchanged(self):
        profile = EntityProfile(
            vat_type="general", income_type="general",
            surcharge_halved_l3=False, effective_date=date(2026, 1, 1),
        )
        result = calculate_vat(
            profile, Decimal("100000"),
            input_tax_l1=Decimal("8000"), output_tax_l1=Decimal("13000"),
            ref_date=date(2026, 6, 30),
        )
        assert result.tax_payable_gross == Decimal("13000.00")
        assert result.tax_payable == Decimal("5000.00")
        assert result.tax_rate == Decimal("0.13")
        assert result.policy_period == "general"
