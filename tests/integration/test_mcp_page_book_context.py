"""Synthetic UI context and the selected MCP book can differ. Do not auto-switch."""
import os
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import models
from helpers import make_headers
from models_finance import AccountMove
from test_support.auth import test_auth_headers as synthetic_auth


@asynccontextmanager
async def isolated_session(db, authenticated_headers):
    boot = (
        "import asyncio, sys; sys.path.insert(0, 'backend'); import workspace; "
        "workspace.get_db_path = lambda: sys.argv[1]; "
        "from mcp_server import server; asyncio.run(server.main())"
    )
    path = db.get_bind().url.database
    assert Path(path).name.startswith("test_integration_")
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-c", boot, path],
        cwd=str(Path(__file__).resolve().parents[2]),
        env={"INVENTORY_WORKSPACE": os.environ["INVENTORY_WORKSPACE"], "PYTHONUTF8": "1",
             "INVENTORY_TEST_MODE": os.environ["INVENTORY_TEST_MODE"],
             "INVENTORY_TEST_RUN_ID": os.environ["INVENTORY_TEST_RUN_ID"],
             "INVENTORY_MCP_ACCESS_TOKEN": authenticated_headers["Authorization"][7:]},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(name, **args):
                reply = await session.call_tool(name, args)
                return json.loads(reply.content[0].text)

            context = await call("get_connection_context")
            assert context["current_account"] is None
            yield call



def state(db):
    db.expire_all()
    return (
        [(t.id, t.account_id, t.type, t.category, t.amount_l1, t.date_l1, t.description, t.is_reversed)
         for t in db.query(models.PersonalTransaction).order_by(models.PersonalTransaction.id)],
        [db.query(m).count() for m in (AccountMove, models.BankTransaction, models.Payment,
                                       models.Receipt, models.Expense)],
        [(b.id, b.balance_l4) for b in db.query(models.BankAccount).order_by(models.BankAccount.id)],
    )


def new_personal(client, i):
    response = client.post("/api/accounts", json={
        "name": f"虚构私人账{i}", "code": f"private-synthetic-{i}", "type": "personal",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_visible_book_and_selected_mcp_book_are_separate(client, db):
    a, b = new_personal(client, 203), new_personal(client, 204)
    for aid, direction, category, day, amount in [
        (a, "expense", "交通", "2026-09-30", "68.20"),
        (b, "income", "兼职", "2026-09-30", "99.00"),
        (b, "expense", "交通", "2026-10-01", "10.00"),
    ]:
        created = client.post("/api/personal", headers=make_headers(account_id=aid),
                              json=dict(type=direction, amount=amount, date=day, category=category))
        assert created.status_code == 200
    before = state(db)
    authorized = synthetic_auth(db=db)

    def show(book, period):
        saved = client.post("/api/ui-context", headers={**make_headers(account_id=book), **authorized},
                            json=dict(account_id=book, page_title="个人流水", period=period, route="/personal"))
        assert saved.status_code == 200 and saved.json()["context"]["account_id"] == book

    async def check():
        async with isolated_session(db, authorized) as call:
            ctx = await call("get_connection_context")
            identity = ctx["identity"]["instance_id"]
            discovered = {item["id"]: item["ledger_uid"] for item in ctx["accounts"]}
            absent = await call("get_ui_context")
            assert absent["available"] is False
            show(b, "2026-09")
            unbound = await call("get_ui_context")
            assert unbound["available"] and unbound["account_id"] == b
            assert (await call("get_pending_confirmations"))["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
            assert (await call("set_current_account", instance_id=identity, account_id=a, ledger_uid=discovered[a]))["ok"]
            # 模拟中文：“我刚换到另一套个人账，这个页面上9月结余多少？”
            ui = await call("get_ui_context")
            selected = (await call("get_connection_context"))["current_account"]["id"]
            assert ui["account_id"] == b and ui["period"] == "2026-09" and selected == a
            sept = dict(date_from="2026-09-01", date_to="2026-09-30")
            # 单独对照未显式切换时，旧选择实际对应的数，不当作用户问题的答案。
            previous = (await call("list_personal_transactions", **sept))["personal_transactions"]
            assert previous["sum_balance"] == -68.2
            assert (await call("set_current_account", instance_id=identity, account_id=ui["account_id"], ledger_uid=discovered[ui["account_id"]]))["ok"]
            same = await call("get_ui_context")
            now = (await call("get_connection_context"))["current_account"]["id"]
            assert now == b
            visible = (await call("list_personal_transactions", **sept))["personal_transactions"]
            assert visible["sum_balance"] == 99 and visible["total"] == 1
            assert (await call("get_pending_confirmations"))["pending"] == []
            # “改下，我问的是十月。” 上下文没变，明确月份优先，不再问账本。
            octo = dict(date_from="2026-10-01", date_to="2026-10-31")
            next_month = (await call("list_personal_transactions", **octo))["personal_transactions"]
            assert next_month["sum_balance"] == -10 and next_month["total"] == 1
            assert state(db) == before
            assert ui.get("account_alignment") == "different" and ui.get("mcp_account_id") == a
            assert "未切换" in ui["note"] and "不同" in ui["note"]
            assert same.get("account_alignment") == "same" and same.get("mcp_account_id") == b
            assert unbound.get("account_alignment") == "unselected"
        async with isolated_session(db, authorized) as call:
            other = await call("get_ui_context")
            assert other["account_id"] == b and other.get("account_alignment") == "unselected"
            assert (await call("get_connection_context"))["current_account"] is None
            assert state(db) == before
    asyncio.run(check())
