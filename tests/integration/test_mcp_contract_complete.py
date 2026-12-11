"""MCP 工具契约必须自解释：任何参数都不能让 agent 去读源码。

遍历 tools/list 暴露的全部工具，展开 $ref 与内联对象，逐个参数要求有 description。
新增工具或新增参数漏写说明，本用例直接失败——这是 agent 黑盒契约的底线。
"""
from helpers import undescribed_schema_properties
from mcp_server import tools


def test_every_tool_parameter_is_described():
    missing = {
        template['name']: undescribed_schema_properties(template['inputSchema'])
        for template in tools.TOOL_TEMPLATES
    }
    assert {name: paths for name, paths in missing.items() if paths} == {}
