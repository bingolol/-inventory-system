"""MCP 录账链路契约必须自解释：agent 只读工具契约，不读源码。

钉住两件事：
1. 六个收件工具的每个输入参数都有中文说明（含 $ref 展开的嵌套字段）；
2. 保存事实的版本号来源写在契约里——取自 get_intake_business 的 revision，
   首次保存传 0，过期返回 INTAKE_FACTS_STALE，且 get_invoice_intake 不冒充版本来源。
"""
from helpers import undescribed_schema_properties
from mcp_server import tools

INTAKE_TOOLS = (
    'get_invoice_intake', 'extract_invoice_intake', 'get_intake_business',
    'save_intake_business_facts', 'preview_intake_business', 'execute_intake_business',
)


def _template(name):
    return {template['name']: template for template in tools.TOOL_TEMPLATES}[name]


def test_every_intake_tool_parameter_is_described():
    templates = {template['name']: template for template in tools.TOOL_TEMPLATES}
    missing = {
        name: undescribed_schema_properties(templates[name]['inputSchema'])
        for name in INTAKE_TOOLS
    }
    assert {name: paths for name, paths in missing.items() if paths} == {}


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
