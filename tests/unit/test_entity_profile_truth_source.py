"""#89：主体画像读取纳税人类型缺值必须报错，不得猜小规模。"""
from types import SimpleNamespace

import pytest

from errors import BusinessError, ErrorCode
from policy.entity_profile import vat_deduction_enabled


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
