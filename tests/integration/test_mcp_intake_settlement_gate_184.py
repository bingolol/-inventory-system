"""Issue #184 — 助手（MCP）侧与销售侧共用同一道收付款方式闸门。

`mcp_server/tools.py::save_intake_business_facts` 走的是和界面同一个
SaveIntakeBusinessFacts 命令，所以闸门只需实现一次；这里把它钉住：
1. 助手保存「销售 + 个人垫付」当场被拒，且没有任何一行落库；
2. 助手保存「采购 + 个人垫付」照旧成功（采购侧行为不变）。
"""
import pytest
from errors import BusinessError, ErrorCode
from helpers import get_account_id
from tests.factories import create_intake, headers

SALE_AND_PERSONAL = {
    'business_kind': 'sale', 'purpose': 'service', 'actual_date': '2026-09-28',
    'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人',
}


def _use_account():
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(), "instance_id": identity["instance_id"],
    })


def test_assistant_saving_sale_with_personal_advance_is_blocked(client, db):
    from mcp_server import tools
    _use_account()
    intake_id = create_intake(client, '助手销售垫付184.pdf')

    with pytest.raises(BusinessError) as raised:
        tools.save_intake_business_facts({
            'intake_id': intake_id, 'expected_revision': 0, 'changes': SALE_AND_PERSONAL})

    assert raised.value.code is ErrorCode.INTAKE_SETTLEMENT_INVALID
    assert '个人垫付' in raised.value.message
    saved = client.get(f'/api/intakes/{intake_id}/business', headers=headers()).json()
    assert saved['revision'] == 0
    assert saved['facts'] == {}


def test_assistant_saving_purchase_with_personal_advance_still_works(client, db):
    from mcp_server import tools
    _use_account()
    intake_id = create_intake(client, '助手采购垫付184.pdf')

    row = tools.save_intake_business_facts({
        'intake_id': intake_id, 'expected_revision': 0, 'changes': {
            'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
            'delivery_completed': True, 'settlement': 'personal', 'advancer_name': '虚构垫付人'}})

    assert row['revision'] == 1
    assert row['facts']['settlement'] == 'personal'
