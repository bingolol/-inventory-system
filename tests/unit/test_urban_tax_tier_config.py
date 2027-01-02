"""#156 账本级城建税档次：唯一映射、三档金额、配置贯通与缺值报错。"""
from datetime import date
from types import SimpleNamespace

import pytest

from accounting_guide.tax_modules import build_module_surcharge
from crud.base import create_account
from enums import ALL_ENUMS, ENUM_LABELS, URBAN_TAX_RATE_TIER_VALUES, TaxpayerType
from errors import BusinessError, ErrorCode
from policy.entity_profile import build_profile
from policy.surcharge_facts import (
    URBAN_CONSTRUCTION_TAX_RATE_CITY,
    URBAN_CONSTRUCTION_TAX_RATE_COUNTY,
    URBAN_CONSTRUCTION_TAX_RATE_OTHER,
    load_surcharge_facts,
    urban_construction_rate_fact,
)
from schemas.account import AccountCreate
from services.accounts import update_account_profile

REF_DATE = date(2026, 9, 30)


def test_tier_to_rate_mapping_is_single_entry():
    """全树唯一的档位→税率映射入口。"""
    assert urban_construction_rate_fact("city") is URBAN_CONSTRUCTION_TAX_RATE_CITY
    assert urban_construction_rate_fact("county") is URBAN_CONSTRUCTION_TAX_RATE_COUNTY
    assert urban_construction_rate_fact("other") is URBAN_CONSTRUCTION_TAX_RATE_OTHER


@pytest.mark.parametrize("tier", [None, "", "town", "CITY"])
def test_missing_or_invalid_tier_never_falls_back_to_city(tier):
    with pytest.raises(BusinessError) as failure:
        load_surcharge_facts(ref_date=REF_DATE, urban_tier=tier)
    assert failure.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert failure.value.data["field"] == "Account.urban_tax_rate_tier_l3"


@pytest.mark.parametrize("tier,urban,total", [
    ("city", 7000.00, 12000.00),
    ("county", 5000.00, 10000.00),
    ("other", 1000.00, 6000.00),
])
def test_three_tier_amounts_for_vat_payable_100000(tier, urban, total):
    module = build_module_surcharge(100000.0, False, tier)

    items = {item["name"]: item for item in module["breakdown"]}
    assert items["城市建设维护税"]["amount"] == urban
    assert items["城市建设维护税"]["rate"] == f"{urban / 1000:.0f}%"
    assert items["教育费附加"]["amount"] == 3000.00
    assert items["地方教育附加"]["amount"] == 2000.00
    assert module["total"] == total
    assert module["is_halved"] is False


def test_profile_carries_account_tier_to_surcharge_module():
    account = SimpleNamespace(
        taxpayer_type_l3="small_scale", type="company",
        surcharge_halved_l3=False, urban_tax_rate_tier_l3="county",
    )
    profile = build_profile(account, REF_DATE)
    assert profile.urban_tax_rate_tier == "county"

    module = build_module_surcharge(100000.0, profile.surcharge_halved_l3,
                                    profile.urban_tax_rate_tier)
    assert module["breakdown"][0]["amount"] == 5000.00


def test_enum_values_labels_and_api_exposure():
    assert URBAN_TAX_RATE_TIER_VALUES == ("city", "county", "other")
    assert ALL_ENUMS["urban_tax_rate_tier"] == URBAN_TAX_RATE_TIER_VALUES
    assert ENUM_LABELS["urban_tax_rate_tier"]["county"] == "县城、镇（5%）"


def test_account_create_schema_requires_identity_and_tier():
    """建账三问（类型/身份/档次）都是必填，不设默认；未知档次照样拒。"""
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AccountCreate(name="新建账本")
    with pytest.raises(ValidationError):
        AccountCreate(name="新建账本", type="company", taxpayer_type="small_scale",
                      urban_tax_rate_tier="town")
    created = AccountCreate(name="新建账本", type="company", taxpayer_type="small_scale",
                            urban_tax_rate_tier="city")
    assert created.urban_tax_rate_tier == "city"


def test_account_tier_is_persisted_and_updateable(db):
    account = create_account(db, "县镇账本", type="company", code="tier-county",
                             taxpayer_type=TaxpayerType.SMALL_SCALE, urban_tax_rate_tier="county")
    assert account.urban_tax_rate_tier_l3 == "county"

    update_account_profile(db, account.id, account.name, urban_tax_rate_tier="other",
                               operator="fixture-tax-profile")
    assert account.urban_tax_rate_tier_l3 == "other"


def test_update_account_profile_rejects_invalid_tier(db):
    account = create_account(db, "市区账本", type="company", code="tier-city",
                             taxpayer_type=TaxpayerType.SMALL_SCALE, urban_tax_rate_tier="city")
    with pytest.raises(BusinessError) as failure:
        update_account_profile(db, account.id, account.name, urban_tax_rate_tier="town",
                               operator="fixture-tax-profile")
    assert failure.value.code is ErrorCode.VALIDATION_ERROR
    assert account.urban_tax_rate_tier_l3 == "city"
