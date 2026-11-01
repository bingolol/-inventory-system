"""Issue #176 — MCP 引导按所属期注入政策 + resource/get_prompt 错误结构不被拍平。

G-15/G-16 的 includes 不含 mcp_server，prompts.py 里的 date.today() 从来没被护栏扫到，
所以这里锁三处真实口径：
1. guide_tax_declaration / guide_month_close 的政策口径按 period 所属期取档。
2. 缺 period 时不注入政策要点，也不回落成硬编码政策文案。
3. read_resource / get_prompt 的 BusinessError 保留 6 字段与 ai_instruction。
"""
import asyncio
import json

from helpers import get_account_id

_SIX_FIELDS = ("code", "message", "action", "action_data", "data", "ai_instruction")


def _use_account():
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(), "instance_id": identity["instance_id"],
    })


def _prompt_text(name: str, arguments: dict) -> str:
    from mcp_server import prompts

    result = prompts.get_prompt(name, arguments)
    return "\n".join(m["content"]["text"] for m in result["messages"])


def test_tax_declaration_guide_uses_period_policy_era(client, db):
    """2025-Q4 申报引导必须注入 2023—2025 档政策，不能是今天的 2026—2027。"""
    _use_account()

    text = _prompt_text("guide_tax_declaration", {"period": "2025-Q4"})

    assert "2023-2025" in text, text
    assert "2026-2027" not in text, text


def test_month_close_guide_uses_period_policy_era(client, db):
    """月结引导同形：政策口径跟着 period 走，不跟 date.today()。"""
    _use_account()

    text = _prompt_text("guide_month_close", {"period": "2025-10"})

    assert "2023-2025" in text, text
    assert "2026-2027" not in text, text


def test_tax_declaration_guide_without_period_has_no_policy_section(client, db):
    """缺 period 宁可少给：不出现政策要点段，改为让 agent 先问所属期。"""
    _use_account()

    text = _prompt_text("guide_tax_declaration", {})

    assert "政策要点" not in text, text
    assert "所属期" in text, text


def test_read_resource_business_error_keeps_six_fields(client, db):
    """resource 侧 BusinessError 必须保留 6 字段，不能拍平成一句 BusinessError: …。"""
    from mcp_server import server

    raw = asyncio.run(server.read_resource("accounting://policy/vat"))

    error = json.loads(raw)["error"]
    assert isinstance(error, dict), raw
    assert all(field in error for field in _SIX_FIELDS), raw
    assert error["code"] == "VAT_POLICY_REF_DATE_REQUIRED"
    assert "STOP_RETRYING" in error["ai_instruction"]


def test_get_prompt_business_error_keeps_six_fields(client, db):
    """属期政策无法判定时，agent 拿到结构化错误与 ai_instruction。"""
    from mcp_server import server

    _use_account()
    result = asyncio.run(server.get_prompt("guide_tax_declaration", {"period": "2022-Q1"}))

    error = json.loads(result.messages[0].content.text)["error"]
    assert all(field in error for field in _SIX_FIELDS), error
    assert error["code"] == "VAT_POLICY_PERIOD_UNSUPPORTED"
    assert error["message"]
