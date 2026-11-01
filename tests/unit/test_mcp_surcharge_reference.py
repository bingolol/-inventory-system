"""#148 附加税参考值单一口径：MCP 建议值与政策事实源、会计指南逐项相等。

护栏前形态：mcp_server/tools.py 自己抄 0.07/0.03/0.02，且只对城建税减半，
与 accounting_guide/tax_modules.build_module_surcharge 的三档减半结果不一致。
"""
from datetime import date
from decimal import Decimal

import pytest

from accounting_guide.tax_modules import build_module_surcharge
from mcp_server.tools import _surcharge_suggested_amounts
from policy.surcharge_facts import (
    URBAN_CONSTRUCTION_TAX_RATE_CITY,
    URBAN_CONSTRUCTION_TAX_RATE_COUNTY,
    URBAN_CONSTRUCTION_TAX_RATE_OTHER,
)

REF_DATE = date(2026, 6, 30)  # 六税两费减半有效期内
_GUIDE_NAME_TO_KEY = {"城市建设维护税": "urban", "教育费附加": "edu", "地方教育附加": "local_edu"}


def _guide_amounts(vat_payable_l1: Decimal, halved: bool) -> dict:
    """会计指南口径的逐项金额（基准 × 税率 × 减半因子，四舍五入到分）。"""
    breakdown = build_module_surcharge(float(vat_payable_l1), halved)["breakdown"]
    return {_GUIDE_NAME_TO_KEY[item["name"]]: Decimal(str(item["amount"])) for item in breakdown}


@pytest.mark.parametrize("halved", [True, False])
@pytest.mark.parametrize("base", ["0.01", "1.00", "213.87", "100000", "300000"])
def test_mcp_suggestion_matches_accounting_guide_item_by_item(base, halved):
    vat_payable_l1 = Decimal(base)

    amounts = _surcharge_suggested_amounts(vat_payable_l1, REF_DATE, halved, edu_exempt=False)

    assert amounts == _guide_amounts(vat_payable_l1, halved)


def test_default_urban_tier_is_the_truth_source_city_rate():
    amounts = _surcharge_suggested_amounts(Decimal("100000"), REF_DATE, False, False)

    assert amounts["urban"] == Decimal("100000") * URBAN_CONSTRUCTION_TAX_RATE_CITY.value


@pytest.mark.parametrize("urban_fact,expected", [
    (URBAN_CONSTRUCTION_TAX_RATE_CITY, "7000.00"),
    (URBAN_CONSTRUCTION_TAX_RATE_COUNTY, "5000.00"),
    (URBAN_CONSTRUCTION_TAX_RATE_OTHER, "1000.00"),
])
def test_urban_tier_switches_from_facts_without_moving_education_rates(urban_fact, expected):
    amounts = _surcharge_suggested_amounts(
        Decimal("100000"), REF_DATE, False, False, urban_rate=urban_fact)

    assert amounts["urban"] == Decimal(expected)
    assert amounts["edu"] == Decimal("3000.00")
    assert amounts["local_edu"] == Decimal("2000.00")


def test_county_tier_and_halving_stack_on_urban_only():
    amounts = _surcharge_suggested_amounts(
        Decimal("100000"), REF_DATE, True, False, urban_rate=URBAN_CONSTRUCTION_TAX_RATE_COUNTY)

    assert amounts == {"urban": Decimal("2500.00"), "edu": Decimal("1500.00"),
                       "local_edu": Decimal("1000.00")}


def test_education_exemption_zeroes_the_two_education_items_only():
    amounts = _surcharge_suggested_amounts(Decimal("100000"), REF_DATE, True, edu_exempt=True)

    assert amounts == {"urban": Decimal("3500.00"), "edu": Decimal("0.00"),
                       "local_edu": Decimal("0.00")}


def test_halving_follows_the_declaration_period_not_today():
    """减半优惠 2027 年底到期：2028 年属期按全额算，且不因事实源过期而崩。"""
    amounts = _surcharge_suggested_amounts(Decimal("100000"), date(2028, 3, 31), True, False)

    assert amounts["urban"] == Decimal("7000.00")
    assert amounts["edu"] == Decimal("3000.00")
