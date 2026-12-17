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


def test_atomic_sale_documents_service_fields_and_initial_status():
    template = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "create_no_invoice_sale_with_receipt")
    schema = template["inputSchema"]
    sale = schema["$defs"][schema["properties"]["sale"]["$ref"].split("/")[-1]]
    status = sale["properties"]["payment_status"]
    assert status["default"] == "unpaid" and "payment_status" not in sale["required"]
    assert status["default"] in status["description"]
    items = sale["properties"]["items"]
    line = schema["$defs"][items["items"]["$ref"].split("/")[-1]]
    assert items["minItems"] == 1 and line["additionalProperties"] is False
    assert set(line["required"]) == {"product_id", "quantity", "gross_unit_price"}
    assert all(key in items["description"] for key in line["required"])
