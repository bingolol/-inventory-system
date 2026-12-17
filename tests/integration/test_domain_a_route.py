"""Routing checks through the real in-process MCP SDK. No direct write operations."""
from asyncio import run
import json

from mcp.shared.memory import create_connected_server_and_client_session

from helpers import get_account_id
from mcp_server.server import server


def test_direct_statement_discovery_and_legacy_warning(client, db, fresh_tables):
    async def go():
        async with create_connected_server_and_client_session(server, raise_exceptions=True) as sdk:
            async def call(tool, **args):
                response = await sdk.call_tool(tool, args)
                assert not response.isError
                return json.loads(response.content[0].text)

            ctx = await call("get_connection_context")
            await call("set_current_account", account_id=get_account_id(), instance_id=ctx["identity"]["instance_id"])
            direct = "get_partner_direct_bank_period"
            legacy = "list_partner_balances"
            index = {item.name: item for item in (await sdk.list_tools()).tools}
            map_text = (await call("get_tool_map"))["tool_map"]
            assert direct in map_text and "查不到不代表结清" in map_text
            assert direct in index[legacy].description and "不能据此催款" in index[legacy].description
            assert "needs_review" in index[direct].description and "不按零" in index[direct].description
            assert all(prop.get("description") for prop in index[direct].inputSchema["properties"].values())
            for side in ("customer", "supplier"):
                result = await call(legacy, party_type=side, start_date="2026-09-01", end_date="2026-09-30")
                # Existing clients can still use the unchanged summary shape; assistant must verify separately.
                assert result["partner_balances"]["items"] == []
                assert result["partner_balances"]["summary"]["partner_count"] == 0
                hint = result["accounting_hint"]
                assert direct in hint and "空表不代表结清" in hint and "跨期不混算" not in hint
                assert result["verification_status"] == "legacy_unverified"

    run(go())
