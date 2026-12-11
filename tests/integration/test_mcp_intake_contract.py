"""MCP 录账链路契约必须自解释：agent 只读工具契约，不读源码。

钉住两件事：
1. 保存事实的版本号来源写在契约里——取自 get_intake_business 的 revision，
   首次保存传 0，过期返回 INTAKE_FACTS_STALE，且 get_invoice_intake 不冒充版本来源；
2. 保存事实的合并语义与预演标识来源写清楚。
全部工具的参数说明齐全由 test_mcp_contract_complete.py 统一守卫。
"""
from mcp_server import tools


def _template(name):
    return {template['name']: template for template in tools.TOOL_TEMPLATES}[name]


def test_save_facts_names_revision_source_and_merge_semantics():
    template = _template('save_intake_business_facts')
    schema = template['inputSchema']
    revision = schema['properties']['expected_revision']['description']
    changes = schema['properties']['changes']['description']
    assert 'get_intake_business' in revision
    assert 'revision' in revision
    assert '0' in revision
    assert 'INTAKE_FACTS_STALE' in revision
    assert '未传字段保持原值' in changes
    assert 'get_intake_business' in template['description']
    assert 'revision' in template['description']


def test_intake_read_points_to_business_revision():
    read = _template('get_invoice_intake')
    business = _template('get_intake_business')
    assert 'get_intake_business' in read['description']
    assert '不含业务事实版本' in read['description']
    assert 'revision' in business['description']
    assert 'expected_revision' in business['description']
    assert '0' in business['description']
