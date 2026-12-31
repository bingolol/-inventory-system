"""Two isolated, synthetic Chinese-workflow replays through the production MCP stdio server.
The choices of tools are specified in this harness, not scored as an LLM evaluation.
"""
import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import json

from mcp import ClientSession
from mcp.client.stdio import stdio_client
from instance_identity import get_runtime_identity
from test_support.auth import test_auth_headers as authenticated_test_headers
from test_support.mcp_stdio import isolated_mcp_parameters
from tests.integration.test_atomic_no_invoice_receipt import (
    _approve, _sizes, _TOOL, api_create_product, get_account_id, models, setup as setup,
)


@asynccontextmanager
async def fresh(db, tmp_path):
    assert not (db.new or db.dirty or db.deleted), "助手连接前合成样本必须已明确提交"
    auth = authenticated_test_headers(account_id=get_account_id(), db=db)
    params = isolated_mcp_parameters(db, auth, tmp_path)
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            async def call(name, args=None):
                reply = await session.call_tool(name, args or {})
                return json.loads(reply.content[0].text)
            catalog = {t.name:t for t in (await session.list_tools()).tools}
            assert "微信是渠道" in catalog["create_receipt"].description
            assert "receipt_summary" in catalog["get_sale_order"].description
            assert "不另问口头确认" in catalog[_TOOL].description
            context = await call("get_connection_context")
            assert context["identity"] == get_runtime_identity()
            assert context["current_account"] is None
            aid = get_account_id()
            book = next(item for item in context["accounts"] if item["id"] == aid)
            bound = await call("set_current_account", {"account_id": aid,
                "instance_id": context["identity"]["instance_id"], "ledger_uid": book["ledger_uid"]})
            assert bound["current_account"]["ledger_uid"] == book["ledger_uid"], bound
            yield call


def test_stdio_partial_hold_and_resume_after_lost_response(client,db,setup,tmp_path):
    p,h,bank=setup
    db.get(models.BankAccount,bank).bank_name="虚构公司微信"
    db.get(models.Customer,p["sale"]["customer_id"]).name="虚构宏达"
    db.get(models.Product,p["sale"]["items"][0]["product_id"]).name="虚构彩打维修"
    db.commit()
    p["sale"].update(business_date="2026-09-03",payment_status="unpaid")
    p["sale"]["items"][0]["gross_unit_price"]="300.00"
    placed=client.post("/api/sales/no-invoice",json=p['sale'],headers=h)
    assert placed.status_code==200, placed.text
    sid=placed.json()["data"]["sale_id"]
    start=_sizes(db)
    initial=db.get(models.BankAccount,bank).balance_l4
    facts=dict(sale_order_id=sid,amount=280,receipt_method="company",receipt_date="2026-09-10",idempotency_key="scenario-280")
    async def exercise():
        async with fresh(db,tmp_path) as call:
            original=await call("get_sale_order",{"order_id":sid})
            assert original["order"]["customer_name"]=="虚构宏达"
            assert original["receipt_summary"]=={"net_received":0,"remaining_receivable":300}
            banks=await call("list_bank_accounts")
            assert "虚构公司微信" in json.dumps(banks,ensure_ascii=False)
            assert not (await call("create_receipt",facts))["ok"]
            assert not (await call("create_receipt",{**facts,"receipt_method":"private_advance"}))["ok"]
            facts["bank_account_id"]=bank
            preview=await call("create_receipt",{**facts,"dry_run":True})
            assert preview["dry_run"] and preview["bank_account_id"]==bank
            # 暂缓，未发卡、未写入，结束会话。
            assert _sizes(db)==start
            assert not client.get("/api/confirm/pending",headers=h).json()["pending"]
        async with fresh(db,tmp_path) as call:
            # 用户随后明确确认 280。模拟系统已处理但调用端丢掉回执。
            await call("create_receipt",facts)
        async with fresh(db,tmp_path) as call:
            detail=await call("get_sale_order",{"order_id":sid})
            assert detail["receipt_summary"] == {"net_received":280,"remaining_receivable":20}, detail
            assert detail["order"]["payment_status"]=="partial" and len(detail["receipts"])==1
            replay=await call("create_receipt",facts)
            assert replay["result"]["_idempotent"],replay
            changed=await call("create_receipt",{**facts,"amount":300})
            assert changed["error"]["code"]=="DUPLICATE_ENTRY",changed
    asyncio.run(exercise())
    assert _sizes(db)==tuple(n+x for n,x in zip(start,(0,1,1,1)))
    assert db.get(models.BankAccount,bank).balance_l4==initial+Decimal("280.00")


def test_stdio_item_correction_and_reconnect(client,db,setup,tmp_path):
    p,h,_=setup
    db.get(models.Product,p["sale"]["items"][0]["product_id"]).name="虚构彩打"
    db.commit()
    item,_=api_create_product(client,h,track_inventory=False,name="虚构硒鼓维护",category="服务")
    p["amount"]="220.00"
    p["sale"]["items"][0]["gross_unit_price"]="220.00"
    q={**p,"sale":{**p["sale"],"items":[{**p["sale"]["items"][0],"product_id":item}]}}
    initial=_sizes(db)
    async def exercise():
        async with fresh(db,tmp_path) as call:
            first=await call(_TOOL,p)
            assert "虚构彩打" in first["summary"]
            hold=await call(_TOOL,q)
            assert hold["error"]["code"]=="CONFIRMATION_CANDIDATE_CONFLICT"
            token=first["confirm_token"]
            assert client.delete("/api/confirm/"+token,headers=h).status_code==200
            assert _sizes(db)==initial
        async with fresh(db,tmp_path) as call:
            draft=await call(_TOOL,{**q,"dry_run":True})
            assert "虚构硒鼓维护" in draft["approval_summary"]
            second=await call(_TOOL,q)
            updated=second["confirm_token"]
            assert updated!=token and "虚构硒鼓维护" in second["summary"]
            assert (await call(_TOOL,q))["confirm_token"]==updated
            _approve(client,h,updated)
            stale=await call(_TOOL,{**p,"confirm_token":token})
            assert stale["error"]["code"]=="CONFIRMATION_CARD_MISMATCH"
            assert _sizes(db)==initial
            await call(_TOOL,{**q,"confirm_token":updated})
        async with fresh(db,tmp_path) as call:
            prior=await call(_TOOL,q)
            assert prior["result"]["idempotent_replay"]
            sale=await call("get_sale_order",{"order_id":prior["result"]["sale_id"]})
            assert sale["items"][0]["product_name"]=="虚构硒鼓维护"
            assert sale["receipt_summary"]=={"net_received":220,"remaining_receivable":0}
    asyncio.run(exercise())
    assert _sizes(db)[:3]==tuple(n+1 for n in initial[:3])

