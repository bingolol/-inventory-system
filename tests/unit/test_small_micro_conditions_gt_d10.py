"""GT-D10：小型微利判定必须同时满足利润、从业人数、资产总额三项法定条件。

月结、A200000 申报、会计指引与税务核对都经由 policy_engine.calculate_income_tax，
本文件直接验证该唯一入口的判定与回显，不另建平行口径。
"""
from datetime import date
from decimal import Decimal

import pytest

from policy.entity_profile import EntityProfile
from policy.policy_engine import calculate_income_tax

REF_DATE = date(2026, 6, 30)
PROFIT = Decimal("500000")
THRESHOLD_PROFIT = Decimal("3000000")


def _profile(*, employee_count=10, total_assets=Decimal("1000000"), income_type="general",
             vat_type="general"):
    return EntityProfile(
        vat_type=vat_type,
        income_type=income_type,
        surcharge_halved_l3=False,
        effective_date=REF_DATE,
        employee_count=employee_count,
        total_assets=total_assets,
    )


def _small_scale(*, employee_count=10, total_assets=Decimal("1000000")):
    return _profile(employee_count=employee_count, total_assets=total_assets,
                    income_type="small_micro", vat_type="small_scale")


def test_general_within_all_three_conditions_gets_small_micro_rate():
    result = calculate_income_tax(_profile(), PROFIT, ref_date=REF_DATE)

    assert result.applied_income_type == "small_micro"
    assert result.tax_payable == Decimal("25000.00")
    assert result.small_micro_unconfirmed is False
    assert "小型微利企业减免" in result.reduction_item


@pytest.mark.parametrize("kwargs, label", [
    pytest.param({"employee_count": 300}, "从业人数恰 300 人", id="employee_at_300"),
    pytest.param({"total_assets": Decimal("50000000")}, "资产总额恰 5000 万",
                 id="assets_at_50m"),
])
def test_condition_at_boundary_is_eligible(kwargs, label):
    """两个条件各自取到边界值时仍算小微（含本数）。"""
    result = calculate_income_tax(_profile(**kwargs), PROFIT, ref_date=REF_DATE)

    assert result.applied_income_type == "small_micro", label
    assert result.tax_payable == Decimal("25000.00"), label


@pytest.mark.parametrize("kwargs, hint", [
    pytest.param({"employee_count": 301}, "从业人数 301 人超过 300 人",
                 id="employee_over_300"),
    pytest.param({"total_assets": Decimal("50000000.01")}, "资产总额",
                 id="assets_over_50m"),
])
def test_condition_over_boundary_is_not_small_micro(kwargs, hint):
    """两个条件各自超边界一点就不再算小微，且提示点名超的是哪一项。"""
    result = calculate_income_tax(_profile(**kwargs), PROFIT, ref_date=REF_DATE)

    assert result.applied_income_type == "general"
    assert result.tax_payable == Decimal("125000.00")
    assert hint in result.reduction_item, result.reduction_item


@pytest.mark.parametrize("kwargs, field_label", [
    pytest.param({"employee_count": None}, "从业人数", id="missing_employee"),
    pytest.param({"total_assets": None}, "资产总额", id="missing_assets"),
])
def test_missing_condition_is_not_treated_as_zero(kwargs, field_label):
    """缺值不折 0：缺哪个条件就标未确认、点名缺项，并按 25% 预缴。"""
    result = calculate_income_tax(_profile(**kwargs), PROFIT, ref_date=REF_DATE)

    assert result.applied_income_type == "general"
    assert result.tax_payable == Decimal("125000.00")
    assert result.small_micro_unconfirmed is True
    assert result.small_micro_missing == field_label
    assert f"{field_label}未采集" in result.reduction_item, result.reduction_item
    assert "按 25% 预缴" in result.reduction_item


def test_both_facts_missing_marks_unconfirmed_with_both_names():
    result = calculate_income_tax(
        _profile(employee_count=None, total_assets=None), PROFIT, ref_date=REF_DATE)

    assert result.small_micro_unconfirmed is True
    assert result.small_micro_missing == "从业人数、资产总额"
    assert "补录" in result.reduction_item


def test_profit_over_threshold_is_not_small_micro_even_with_facts():
    result = calculate_income_tax(
        _profile(), THRESHOLD_PROFIT + Decimal("1"), ref_date=REF_DATE)

    assert result.applied_income_type == "general"
    assert "年应纳税所得额超过" in result.reduction_item


def test_personal_income_type_is_unaffected():
    result = calculate_income_tax(
        _profile(income_type="personal", employee_count=None, total_assets=None),
        PROFIT, ref_date=REF_DATE)

    assert result.applied_income_type == "personal"
    assert result.tax_payable == Decimal("0.00")


PROFIT_2M = Decimal("2000000")


@pytest.mark.parametrize("kwargs, hint", [
    pytest.param({"employee_count": 301}, "从业人数", id="employee_over_300"),
    pytest.param({"total_assets": Decimal("50000000.01")}, "资产总额",
                 id="assets_over_50m"),
])
def test_small_scale_over_limit_pays_25_percent_not_5_percent(kwargs, hint):
    """公司+小规模是建账默认组合：利润 200 万但条件超限，必须 50 万而非 10 万。"""
    result = calculate_income_tax(
        _small_scale(**kwargs), PROFIT_2M, ref_date=REF_DATE)

    assert result.applied_income_type == "general"
    assert result.tax_payable == Decimal("500000.00")
    assert result.small_micro_unconfirmed is False
    assert hint in result.reduction_item, result.reduction_item


def test_small_scale_missing_facts_is_unconfirmed_and_pays_25_percent():
    """缺值不折 0、不当作符合：小规模同样按 25% 预缴并给出补录提示。"""
    result = calculate_income_tax(
        _small_scale(employee_count=None, total_assets=None), PROFIT_2M, ref_date=REF_DATE)

    assert result.applied_income_type == "general"
    assert result.tax_payable == Decimal("500000.00")
    assert result.small_micro_unconfirmed is True
    assert result.small_micro_missing == "从业人数、资产总额"
    assert "按 25% 预缴" in result.reduction_item
    assert "补录" in result.reduction_item


def test_small_scale_within_all_conditions_still_gets_5_percent():
    result = calculate_income_tax(_small_scale(), PROFIT_2M, ref_date=REF_DATE)

    assert result.applied_income_type == "small_micro"
    assert result.tax_payable == Decimal("100000.00")
