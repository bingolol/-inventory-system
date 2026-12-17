"""Personal book correction, synthetic Chinese turns selected manually; real stdio, HTTP and SQLite."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import models
from factories import ensure_default_account
from helpers import get_account_id, make_headers
from models_finance import AccountMove, Ledger


@asynccontextmanager
async def personal_session(db, folder, aid):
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
        env={"INVENTORY_WORKSPACE": str(folder), "PYTHONUTF8": "1"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(name, **args):
                reply = await session.call_tool(name, args)
                return json.loads(reply.content[0].text)

            context = await call("get_connection_context")
            assert context["current_account"] is None
            bound = await call("set_current_account", account_id=aid,
                               instance_id=context["identity"]["instance_id"])
            assert "error" not in bound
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


def new_personal(db, i):
    aid = get_account_id() + i
    code = f"private-synthetic-{i}"
    ensure_default_account(db, account_id=aid, code=code, name=f"虚构私人账{i}")
    db.get(models.Account, aid).type = "personal"
    db.query(Ledger).filter_by(code=code).one().type = "personal"
    db.commit()
    return aid


TX = dict(type="expense", category="餐饮", amount="68.20", date="2026-09-30",
          description="虚构周三晚款")
CHANGE = "update_personal_txn"


def test_personal_direction_and_reconnect(client, db, tmp_path):
    book = new_personal(db, 201)
    other = new_personal(db, 202)
    original = state(db)

    async def scenario():
        async with personal_session(db, tmp_path, other) as call:
            assert (await call("create_personal_txn", **TX))["ok"]
        async with personal_session(db, tmp_path, book) as call:
            added = await call("create_personal_txn", **TX)
            previous = added["result"]["id"]
            assert (await call("create_personal_txn", **{**TX, "category": "交通", "description": "虚构出行"}))["ok"]
            assert (await call("create_personal_txn", **{**TX, "date": "2026-10-01"}))["ok"]
            before = state(db)
            filters = dict(date_from="2026-09-30", date_to="2026-09-30")
            rows = (await call("list_personal_transactions", **filters))["personal_transactions"]
            assert rows["total"] == 2 and rows["sum_expense"] == 136.4
            assert [x["transaction_id"] for x in rows["items"] if x["description"] == TX["description"]] == [previous]
            # “周三晚款那笔记反了，是收入，不是支出。” 原分类只可用于支出，不能自动保留。
            answers = []
            for dry in [True, False]:
                reply = await call(CHANGE, tx_id=previous, type="income", dry_run=dry)
                answers.append(reply.get("error", {}).get("code"))
            reread = (await call("list_personal_transactions", **filters))["personal_transactions"]
            print("MCP direction-only:", answers, [(r["type"],r["category"],r["amount"]) for r in reread["items"]])
            assert answers == ["PERSONAL_CATEGORY_INVALID"] * 2
            assert state(db) == before
            # “是兼职。金额和日期没变，先看一眼。” 只补这一个缺项。
            valid = dict(tx_id=previous, type="income", category="兼职")
            draft = await call(CHANGE, **valid, dry_run=True)
            assert draft["dry_run"] and draft["amount_with_tax"] == 68.2
            assert draft["date"] == TX["date"] and draft["category"] == "兼职" and draft["type"] == "income"
            assert state(db) == before
            # “确认改。” 正式后按原编号重试，不另记。
            corrected = await call(CHANGE, **valid)
            new_id = corrected["result"]["id"]
            assert new_id != previous
            after = state(db)
            assert after[1:] == original[1:]
            for dry in [True, False]:
                stale = await call(CHANGE, **valid, dry_run=dry)
                assert stale["error"]["code"] == "ORDER_NOT_FOUND" and state(db) == after
        async with personal_session(db, tmp_path, book) as call:
            seen = (await call("list_personal_transactions", **filters))["personal_transactions"]
            assert seen["total"] == 2 and seen["sum_expense"] == seen["sum_income"] == 68.2
            assert seen["sum_balance"] == 0 and {r["category"] for r in seen["items"]} == {"兼职", "交通"}
            only = [r for r in seen["items"] if r["type"] == "income"]
            assert only == [dict(type="income", category="兼职", transaction_id=new_id,
                                 amount=68.2, date=TX["date"], description=TX["description"])]
            assert db.get(models.PersonalTransaction, previous).is_reversed
            assert db.get(models.PersonalTransaction, new_id).account_id == book
            full = (await call("list_personal_transactions"))["personal_transactions"]
            assert full["total"] == 3 and full["sum_balance"] == -68.2
            identity = (await call("get_connection_context"))["identity"]["instance_id"]
            assert (await call("set_current_account", account_id=other, instance_id=identity))["ok"]
            elsewhere = (await call("list_personal_transactions", **filters))["personal_transactions"]
            assert elsewhere["total"] == 1 and elsewhere["sum_balance"] == -68.2
            assert state(db) == after
            print("MCP corrected: income=68.20 spent=68.20 net=0; October=-68.20 second book=-68.20; corporate unchanged")
    asyncio.run(scenario())


def test_web_api_personal_direction(client, db):
    aid = new_personal(db, 201)
    headers = make_headers(account_id=aid)
    txid = client.post("/api/personal", json=TX, headers=headers).json()["id"]
    before = state(db)
    endpoint = f"/api/personal/{txid}"
    failed = client.put(endpoint, json={"type":"income"}, headers=headers)
    print("HTTP direction-only:", failed.status_code, failed.json().get("category"))
    assert failed.status_code == 422 and "PERSONAL_CATEGORY_INVALID" in failed.text
    assert state(db) == before
    corrected = client.put(endpoint, json={"type":"income", "category":"兼职"}, headers=headers)
    assert corrected.status_code == 200, corrected.text
    info = corrected.json()
    assert info["category"] == "兼职" and info["type"] == "income" and Decimal(str(info["amount"])) == Decimal("68.20")
    assert info["date"].startswith(TX["date"]) and state(db)[1:] == before[1:]
