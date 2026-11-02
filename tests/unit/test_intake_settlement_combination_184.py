"""#184：收付款方式与业务类型的组合只有一条判据，且由 enums 数据驱动。

覆盖：销售+个人垫付被拒且消息给出合法值、其余组合放行、事实不全时不误判、
改 enums 允许集合判据立刻跟着变（证明没有第二套硬编码分支）、/api/enums 出口形状。
"""
import pytest

import enums
from errors import BusinessError
from schemas.intake_business import assert_settlement_matches_kind

pytestmark = pytest.mark.unit


def _error_of(facts):
    with pytest.raises(BusinessError) as raised:
        assert_settlement_matches_kind(facts)
    return raised.value.to_dict()['error']


def test_sale_with_personal_advance_is_rejected_with_chinese_legal_values():
    error = _error_of({'business_kind': 'sale', 'settlement': 'personal'})

    assert error['code'] == 'INTAKE_SETTLEMENT_INVALID'
    assert '个人垫付' in error['message']
    assert '公司账户收付款' in error['message']        # 合法值清单由 enums 渲染，不是手写
    assert 'sale' not in error['message']              # 播报里不出现英文内部标识


@pytest.mark.parametrize('kind', sorted(enums.INTAKE_BUSINESS_KIND_LABELS))
def test_every_allowed_combination_passes(kind):
    for settlement in enums.INTAKE_SETTLEMENT_BY_BUSINESS_KIND[kind]:
        assert assert_settlement_matches_kind({'business_kind': kind, 'settlement': settlement}) is None


@pytest.mark.parametrize('facts', [
    {'business_kind': 'sale'},                         # 收付款方式还没确认
    {'settlement': 'personal'},                        # 业务类型还没确认
    {},                                                # 两者都空
])
def test_incomplete_facts_are_left_to_the_missing_field_check(facts):
    assert assert_settlement_matches_kind(facts) is None


def test_combination_rule_is_data_driven(monkeypatch):
    """判据必须读 enums 的允许集合：往里加一条限制，行为当场改变。"""
    monkeypatch.setitem(enums.INTAKE_SETTLEMENT_BY_BUSINESS_KIND, 'expense', ('unpaid',))

    assert _error_of({'business_kind': 'expense', 'settlement': 'personal'})['code'] == \
        'INTAKE_SETTLEMENT_INVALID'


def test_save_and_preview_share_one_implementation():
    """保存事实与预演必须引用同一个函数——第二套判据一出现就红。"""
    import commands.intake_business_commands as save_commands
    import services.intake_business as preview_service

    assert save_commands.assert_settlement_matches_kind is assert_settlement_matches_kind
    assert preview_service.assert_settlement_matches_kind is assert_settlement_matches_kind


def test_enums_export_the_combination_for_frontend_dropdown():
    allowed = enums.ALL_ENUMS['intake_settlement_by_business_kind']

    assert allowed['sale'] == ['unpaid', 'company']
    assert 'personal' in allowed['purchase']
    assert allowed['sale'] == list(enums.INTAKE_SETTLEMENT_BY_BUSINESS_KIND['sale'])
    assert enums.ENUM_LABELS['intake_settlement']['personal'] == '个人垫付'
