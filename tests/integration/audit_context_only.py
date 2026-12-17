"""本地合成对话决策回放，不是已登录 Codex 实例，也不把手工选工具当作模型准确率。"""
import asyncio, json
from copy import deepcopy
from decimal import Decimal
from tests.integration.test_atomic_no_invoice_receipt import _mcp, _sizes, _approve, setup, server, models, api_create_product

def tool(name, **args):
    r=asyncio.run(server.call_tool(name, deepcopy(args)))
    items=r if isinstance(r,list) else r.content
    return json.loads(items[0].text)

def test_partial_mark_cancel_resume_and_distinct_second(client, db, setup):
    p,h,other=setup
    product=p['sale']['items'][0]['product_id']
    db.get(models.Product, product).name="虚构彩打维修"
    db.get(models.Customer, p["sale"]["customer_id"]).name="虚构宏达"
    db.get(models.BankAccount,p["bank_account_id"]).bank_name="虚构对公"
    db.get(models.BankAccount,other).bank_name="虚构公司微信"
    db.commit()
    p['sale'].update(business_date="2026-09-03",payment_status="unpaid")
    p['sale']['items'][0]['gross_unit_price']="300.00"
    placed=tool('create_no_invoice_sale',**p["sale"])['result']
    sid=placed['entity_id']
    listing=tool('list_sale_orders')['sale_orders']
    assert len(listing)==1 and listing[0]['id']==sid
    detail=tool('get_sale_order',order_id=sid)
    assert detail['order']['customer_name']=='虚构宏达' and detail['order']['total_price']==300
    assert detail['items'][0]['product_name']=='虚构彩打维修' and detail['receipts']==[]
    base=_sizes(db)
    before=db.get(models.BankAccount,other).balance_l4
    facts=dict(sale_order_id=sid,amount=280,receipt_method="company",receipt_date="2026-09-10",idempotency_key="story-verified-280")
    missing=tool("create_receipt",**facts)
    assert not missing["ok"] and _sizes(db)==base
    private=tool("create_receipt",**{**facts,"receipt_method":"private_advance"})
    assert not private["ok"] and _sizes(db)==base
    facts.update(bank_account_id=other)
    preview=tool("create_receipt",**facts,dry_run=True)
    assert preview["dry_run"] and preview["bank_account_id"]==other
    assert not client.get("/api/confirm/pending",headers=h).json()['pending']
    assert _sizes(db)==base
    # 用户只说“先别记”，此处不调用任何写工具，无需撤销已存在的销售单。
    assert tool("get_sale_order",order_id=sid)['receipts']==[]
    assert _sizes(db)==base
    # 用户随后明确确认实收 280。
    reply=tool("create_receipt",**facts,dry_run=False)
    assert reply["ok"],reply
    reread=tool('get_sale_order',order_id=sid)
    assert reread["receipt_summary"] == {"net_received":280,"remaining_receivable":20}
    assert reread["order"]["payment_status"]=="partial",reread
    assert len(reread["receipts"])==1
    assert reread["order"]["total_price"]-sum(r["amount"] for r in reread["receipts"])==20
    after=_sizes(db)
    assert after==tuple(n+d for n,d in zip(base,(0,1,1,1)))
    assert db.get(models.BankAccount,other).balance_l4==before+Decimal("280.00")
    for _ in range(2):
        replay=tool("create_receipt",**facts)
        assert replay["result"]["_idempotent"] and _sizes(db)==after
    assert tool("create_receipt",**{**facts,"amount":300})["error"]["code"]=="DUPLICATE_ENTRY"
    assert _sizes(db)==after
    # 第二笔确为独立的剩余 20 元到账。
    assert tool("create_receipt",**{**facts,"amount":20,"idempotency_key":"story-verified-20"})["ok"]
    reread=tool("get_sale_order",order_id=sid)
    assert len(reread['receipts'])==2 and reread['order']['payment_status']=='paid',reread
    assert reread['receipt_summary'] == dict(net_received=300,remaining_receivable=0)
    assert sum(r['amount'] for r in reread['receipts'])==300
    assert _sizes(db)==tuple(n+d for n,d in zip(base,(0,2,2,2)))
    assert db.get(models.BankAccount,other).balance_l4==before+Decimal("300.00")

def test_same_amount_correction_then_separate_real_sale(client, db, setup):
    p,h,_=setup
    p['amount']='220.00';p['sale']['items'][0]['gross_unit_price']='220.00'
    db.get(models.Product,p['sale']['items'][0]['product_id']).name='虚构彩打'
    db.commit()
    replacement,_=api_create_product(client,h,track_inventory=False,name='虚构硒鼓维护',category='服务')
    start=_sizes(db)
    c1=_mcp(p)
    assert '虚构彩打' in c1['summary']
    q=deepcopy(p);q['sale']['items'][0]['product_id']=replacement
    assert _mcp(q)['error']['code']=='CONFIRMATION_CANDIDATE_CONFLICT'
    assert client.delete('/api/confirm/'+c1['confirm_token'],headers=h).status_code==200
    assert _sizes(db)==start
    draft=_mcp({**q,'dry_run':True})
    assert '虚构硒鼓维护' in draft['approval_summary']
    c2=_mcp(q)
    assert _mcp(q)['confirm_token']==c2['confirm_token'] and c1['confirm_token']!=c2['confirm_token']
    _approve(client,h,c2['confirm_token'])
    assert _mcp({**p,'confirm_token':c1['confirm_token']})['error']['code']=='CONFIRMATION_CARD_MISMATCH'
    assert _sizes(db)==start
    first=_mcp({**q,'confirm_token':c2['confirm_token']})['result']
    one=_sizes(db)
    assert one[:3]==tuple(n+1 for n in start[:3])
    assert _mcp(q)['result']['idempotent_replay'] and _sizes(db)==one
    q2=deepcopy(q);q2['sale']['idempotency_key']='another-verified-fact'
    c3=_mcp(q2)
    assert c3['confirm_token']!=c2['confirm_token'] and _sizes(db)==one
    _approve(client,h,c3['confirm_token'])
    second=_mcp({**q2,'confirm_token':c3['confirm_token']})['result']
    assert second['sale_id']!=first['sale_id'] and second['receipt_id']!=first['receipt_id']
    assert _sizes(db)[:3]==tuple(n+2 for n in start[:3])

