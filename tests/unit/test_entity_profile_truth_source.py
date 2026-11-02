"""#89：主体画像读取纳税人类型缺值必须报错，不得猜小规模。"""
from types import SimpleNamespace

import pytest

from errors import BusinessError, ErrorCode
from policy.entity_profile import build_profile, vat_deduction_enabled


@pytest.mark.parametrize("taxpayer_type", [None, ""])
def test_vat_deduction_enabled_missing_taxpayer_type_raises(taxpayer_type):
    account = SimpleNamespace(taxpayer_type_l3=taxpayer_type)
    with pytest.raises(BusinessError) as failure:
        vat_deduction_enabled(account)
    assert failure.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert failure.value.data["field"] == "Account.taxpayer_type_l3"


def test_vat_deduction_enabled_keeps_identity_context_mapping():
    assert vat_deduction_enabled(SimpleNamespace(taxpayer_type_l3="general")) is True
    assert vat_deduction_enabled(SimpleNamespace(taxpayer_type_l3="small_scale")) is False


# ── 审查 H2：build_profile 残留猜值收敛 ──


def _account(taxpayer_type_l3="small_scale", type_="company", surcharge_halved_l3=False):
    return SimpleNamespace(
        taxpayer_type_l3=taxpayer_type_l3, type=type_,
        surcharge_halved_l3=surcharge_halved_l3,
    )


@pytest.mark.parametrize("taxpayer_type", [None, ""])
def test_build_profile_missing_taxpayer_type_raises(taxpayer_type):
    account = _account(taxpayer_type_l3=taxpayer_type)
    with pytest.raises(BusinessError) as failure:
        build_profile(account)
    assert failure.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert failure.value.data["field"] == "Account.taxpayer_type_l3"
    assert failure.value.data["field_label"] == "纳税人类型"


def test_build_profile_account_none_raises_validation_error():
    with pytest.raises(BusinessError) as failure:
        build_profile(None)
    assert failure.value.code is ErrorCode.VALIDATION_ERROR
    assert "账本信息缺失" in failure.value.data["details"]


@pytest.mark.parametrize("taxpayer_type", [None, ""])
def test_build_profile_override_keeps_backfill_semantics(taxpayer_type):
    """传 vat_type_override 时不读身份、不抛（历史月份回溯语义）。"""
    account = _account(taxpayer_type_l3=taxpayer_type)
    profile = build_profile(account, vat_type_override="general")
    assert profile.vat_type == "general"
    assert profile.income_type == "general"


@pytest.mark.parametrize("taxpayer_type,expected_income", [
    ("small_scale", "small_micro"),
    ("general", "general"),
])
def test_build_profile_normal_mapping_unchanged(taxpayer_type, expected_income):
    account = _account(taxpayer_type_l3=taxpayer_type, surcharge_halved_l3=True)
    profile = build_profile(account)
    assert profile.vat_type == taxpayer_type
    assert profile.income_type == expected_income
    assert profile.surcharge_halved_l3 is True


def test_build_profile_personal_type_maps_personal_income():
    account = _account(taxpayer_type_l3="small_scale", type_="personal")
    profile = build_profile(account)
    assert profile.income_type == "personal"
