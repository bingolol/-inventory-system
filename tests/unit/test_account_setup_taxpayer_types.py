"""注册页纳税人身份下拉与建账校验必须同源（#403）

原状：`/api/enums` 的 `taxpayer_type` 下发全部 3 个身份（含 small_micro），
而 `validate_initial_tax_fields` 只收 2 个。用户在注册页选中「小型微利企业」
必然 422，首次建号失败——界面上的选项与接口的合法值各抄一份清单。

修法：`enums.ACCOUNT_SETUP_TAXPAYER_TYPES` 命名建账身份子集，注册页下拉
（`ALL_ENUMS['account_setup_taxpayer_type']`）与校验共用它。
"""
import pytest

import enums
from errors import BusinessError, ErrorCode
from services.taxpayer_history import validate_initial_tax_fields


def test_注册页下拉每个值都能过建账校验():
    """界面给得出的选项，接口必须收得下——这是注册流程能走通的前提。"""
    offered = enums.ALL_ENUMS["account_setup_taxpayer_type"]
    assert offered, "注册页下拉不能为空"
    for value in offered:
        # 不抛异常即为通过
        validate_initial_tax_fields(value, enums.URBAN_TAX_RATE_TIER_VALUES[0])


def test_建账身份子集不含小型微利():
    """small_micro 是按利润与三项法定条件判定的所得税优惠资格，不是建账身份。"""
    assert enums.TaxpayerType.SMALL_MICRO not in enums.ACCOUNT_SETUP_TAXPAYER_TYPES


def test_建账身份子集是纳税人身份枚举的真子集():
    offered = set(enums.ACCOUNT_SETUP_TAXPAYER_TYPES)
    assert offered <= set(enums.TAXPAYER_TYPE_VALUES)
    assert offered == {enums.TaxpayerType.SMALL_SCALE, enums.TaxpayerType.GENERAL}


def test_小型微利仍被建账校验拒绝():
    """收紧下拉不等于放宽校验：直接调接口传 small_micro 仍然要拒绝。"""
    with pytest.raises(BusinessError) as exc:
        validate_initial_tax_fields(
            enums.TaxpayerType.SMALL_MICRO, enums.URBAN_TAX_RATE_TIER_VALUES[0])
    assert exc.value.code is ErrorCode.VALIDATION_ERROR


def test_建账身份子集与增值税申报身份同源():
    """两个子集当前取值相同，但语义不同（一个管建账、一个管申报），
    共用同一份定义避免将来改一处漏一处。"""
    assert (enums.ACCOUNT_SETUP_TAXPAYER_TYPES
            is enums.VAT_FILING_TAXPAYER_TYPES)
