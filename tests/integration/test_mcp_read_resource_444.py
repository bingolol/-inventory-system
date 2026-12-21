"""Issue #444 — accounting:// 资源读侧接线：read_accounting_resource 工具。

客户端的 resources/list 只返回具体资源、不返回参数化模板，prompts.py 里的
「去读 accounting://…」在只注册模板时读不到。本工具与 resources.read_resource
共用实现，是这些引导词唯一可用的读入口。
"""
from pathlib import Path

import pytest

from errors import BusinessError, ErrorCode

REPO_ROOT = Path(__file__).resolve().parents[2]


def _template(name):
    from mcp_server import tools

    return next(t for t in tools.TOOL_TEMPLATES if t["name"] == name)


def test_tool_is_registered_with_uri_argument():
    from mcp_server import tools

    template = _template("read_accounting_resource")
    assert "read_accounting_resource" in tools.TOOL_HANDLERS
    schema = template["inputSchema"]
    assert schema["required"] == ["uri"]
    assert schema["additionalProperties"] is False
    assert "accounting://" in template["description"]


def test_reads_policy_snapshot_by_ref_date():
    from mcp_server import tools

    uri = "accounting://policy/vat?ref_date=2025-06-30"
    result = tools.read_accounting_resource({"uri": uri})

    assert result["ok"] is True
    assert result["uri"] == uri
    assert result["resource"]["ref_date"] == "2025-06-30"
    assert result["resource"]["small_scale_policy_period"] == "2023-2025"


def test_missing_ref_date_keeps_structured_business_error():
    from mcp_server import tools

    with pytest.raises(BusinessError) as caught:
        tools.read_accounting_resource({"uri": "accounting://policy/vat"})

    assert caught.value.code is ErrorCode.VAT_POLICY_REF_DATE_REQUIRED


def test_unsupported_uri_is_validation_error():
    from mcp_server import tools

    with pytest.raises(BusinessError) as caught:
        tools.read_accounting_resource({"uri": "accounting://not-a-resource"})

    assert caught.value.code is ErrorCode.VALIDATION_ERROR
    assert "不支持这个会计资源地址" in caught.value.message


@pytest.mark.parametrize("uri", [
    "accounting://not-a-resource",
    "accounting://policy/vat?ref_date=abc",
    "accounting://policy/vat/applicable",
    "accounting://report/balance-sheet",
    "accounting://report/balance-sheet?date=abc",
    "accounting://report/income-statement?start=abc&end=2026-06-30",
    "accounting://report/income-statement?start=2026-06-01",
])
def test_validation_errors_are_chinese_without_raw_exception_text(uri):
    from mcp_server import tools

    with pytest.raises(BusinessError) as caught:
        tools.read_accounting_resource({"uri": uri})

    assert caught.value.code is ErrorCode.VALIDATION_ERROR
    message = caught.value.message
    for raw in ("Invalid", "isoformat", "must be", "full_path", "resource URI",
                "balance-sheet resource", "vat/applicable resource", "income-statement resource"):
        assert raw not in message, (uri, message)
    assert any(word in message for word in ("不支持", "必须提供", "格式不对")), (uri, message)


@pytest.mark.parametrize("arguments", [{}, {"uri": "   "}, {"uri": 123}])
def test_blank_uri_is_rejected(arguments):
    from mcp_server import tools

    with pytest.raises(BusinessError) as caught:
        tools.read_accounting_resource(arguments)

    assert caught.value.code is ErrorCode.VALIDATION_ERROR


def test_prompts_name_the_reader_tool_for_every_uri():
    """每处 accounting:// 指引都要点名读入口，否则助手只能凭记忆答。"""
    lines = (REPO_ROOT / "mcp_server" / "prompts.py").read_text(encoding="utf-8").splitlines()
    mentions = [i for i, line in enumerate(lines) if "accounting://" in line]

    assert mentions, "prompts.py 里没有 accounting:// 指引"
    for index in mentions:
        context = "".join(lines[max(0, index - 1):index + 2])
        assert "read_accounting_resource" in context, lines[index]


def test_tool_is_grouped_in_tool_map():
    from mcp_server import tool_map

    grouped = [name for _title, _note, names in tool_map.FLOWS for name in names]
    assert "read_accounting_resource" in grouped
