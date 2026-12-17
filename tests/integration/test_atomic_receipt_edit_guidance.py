"""改口、续办与另一笔真实收款不能使用同一种指引。"""
import asyncio
from copy import deepcopy

from mcp_server import server, tools
from tests.integration.test_atomic_no_invoice_receipt import (
    _TOOL, _mcp, _sizes, setup,  # noqa: F401
)


def test_atomic_edit_and_approval_hints_agree_without_requesting_a_second_key(client, db, setup):
    facts, headers, _ = setup
    before = _sizes(db)
    advertised = next(t for t in asyncio.run(server.list_tools()) if t.name == _TOOL)
    draft = _mcp({**facts, "dry_run": True})
    for hint in (advertised.description, draft["message"]):
        assert "同一笔改口" in hint and "不换键" in hint and "重新预演" in hint
        assert "取消" in hint and "结果不明" in hint
        assert "不带旧令牌" in hint and "另一笔才用新键" in hint
    assert "确认后再传" not in advertised.inputSchema["properties"]["dry_run"]["description"]
    pending = _mcp(facts)
    token = pending["confirm_token"]
    try:
        assert "原意未变" in pending["ai_instruction"] and "改口" in pending["ai_instruction"]
        hint = tools.get_pending_confirmations({})["accounting_hint"]
        assert "原意未变" in hint and "不代表未入账" in hint
        assert _sizes(db) == before
    finally:
        assert client.delete(f"/api/confirm/{token}", headers=headers).status_code == 200


def test_explicit_rate_changes_approval_and_preview_but_not_the_input(client, db, setup):
    facts, _, _ = setup
    before = _sizes(db)
    snapshots = []
    for entered, label in (("0.060", "6%"), ("0.13", "13%")):
        candidate = deepcopy(facts)
        candidate["sale"]["tax_rate"] = entered
        preview = _mcp({**candidate, "dry_run": True})
        text = preview["approval_summary"]
        assert f"填入税率 {label}" in text and len(text) <= 500
        assert preview["request"]["sale"]["tax_rate"] == entered
        snapshots.append(text)
    assert snapshots[0] != snapshots[1] and _sizes(db) == before


def test_ordinary_receipt_is_not_an_atomic_sale_approval():
    tools_by_name = {t.name: t for t in asyncio.run(server.list_tools())}
    existing = tools_by_name["create_receipt"].description
    combined = tools_by_name[_TOOL].description
    assert "微信是渠道" in existing and "先核对归属" in existing
    assert "先预演，确认后正式执行" in existing and "不另发应用确认卡" in existing
    assert "申请一条应用待批准项" in combined and "不另问口头确认" in combined
