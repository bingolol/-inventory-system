"""界面上下文：前端上报、MCP 读取，读不到时不猜。

判据：AI 要少问一句，就得知道用户此刻在看哪个月/哪个页面；这条链路的
每一环都必须「读不到就是空」，绝不能凭空给一个默认期间。
"""
import pytest

from helpers import get_account_id, headers
from test_support.auth import test_auth_headers as authenticated_test_headers


@pytest.fixture
def mcp(client, fresh_tables, db, monkeypatch):
    from mcp_server import account_context, tools

    # Use the same real test login for HTTP and MCP. A page snapshot belongs
    # to that authenticated session; no default account or token is inferred.
    auth = authenticated_test_headers(account_id=get_account_id(), db=db)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    book = next(b for b in context["accounts"] if b["id"] == get_account_id())
    selected = tools.set_current_account({"account_id": book["id"], "ledger_uid": book["ledger_uid"],
                                         "instance_id": context["identity"]["instance_id"]})
    assert selected["current_account"]["ledger_uid"] == book["ledger_uid"]
    yield tools, db


def _save(client, **payload):
    aid = get_account_id()
    response = client.post("/api/ui-context", headers=headers(aid), json={"account_id": aid, **payload})
    assert response.status_code == 200, response.text
    return response


class Test界面上下文:
    def test_前端未上报时返回不可用而不是猜(self, mcp):
        """没有任何上报：available=False，并明确要求问用户。"""
        tools, _ = mcp
        context = tools.get_ui_context({})
        assert context["ok"] is True
        assert context["available"] is False
        assert "问用户" in context["note"]

    def test_前端上报后可读回页面与期间(self, client, mcp):
        """上报之后 AI 能读到页面、期间与账本。"""
        tools, _ = mcp
        _save(client, route="/finance/reports/balance-sheet", page_title="资产负债表", period="2026-11")

        context = tools.get_ui_context({})
        assert context["available"] is True
        assert context["page_title"] == "资产负债表"
        assert context["period"] == "2026-11"
        assert context["account_id"] == get_account_id()
        assert "2026-11" in context["note"]

    def test_覆盖写只保留最新状态(self, client, mcp):
        """上下文只有「此刻」有意义：后一次上报覆盖前一次。"""
        tools, _ = mcp
        _save(client, route="/a", page_title="页面甲", period="2026-10")
        _save(client, route="/b", page_title="页面乙", period="2026-11")

        context = tools.get_ui_context({})
        assert context["page_title"] == "页面乙"
        assert context["period"] == "2026-11"

    def test_读取接口与工具同源(self, client, mcp):
        """GET /api/ui-context 与 MCP 工具读的是同一份数据。"""
        tools, _ = mcp
        _save(client, route="/expense-outlay", page_title="费用支出", period="2026-09")

        via_http = client.get("/api/ui-context", headers=headers()).json()
        via_tool = tools.get_ui_context({})
        assert via_http["period"] == via_tool["period"] == "2026-09"
        assert via_http["page_title"] == via_tool["page_title"] == "费用支出"
