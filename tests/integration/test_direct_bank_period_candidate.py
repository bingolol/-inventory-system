"""Cross-month customer statement includes period receipt for an older sale."""
from asyncio import run
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
import json

from mcp.shared.memory import create_connected_server_and_client_session
import pytest
from commands import confirmation
from factories import api_create_customer, api_create_product, api_create_supplier, ensure_default_account
from helpers import get_account_id, make_headers
import models
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, SaleReturn
from mcp_server import account_context
from mcp_server.server import server
from test_support.auth import test_auth_headers as authenticated_test_headers
from tests.integration.test_atomic_no_invoice_receipt import _approve


@pytest.fixture
def manual():
    token=confirmation._auto_confirm.set(False)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


def test_september_statement_includes_receipt_against_august_sale(client,db,fresh_tables,manual,monkeypatch):
    aid=get_account_id()
    other=aid+97
    ensure_default_account(db,account_id=aid,taxpayer_type="general",identity="confirmed")
    ensure_default_account(db,account_id=other,name="虚构另一账本",code="separate-return-q",taxpayer_type="general",identity="confirmed")
    db.commit()
    h={**make_headers("user",account_id=aid), **authenticated_test_headers(account_id=aid,db=db)}
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN",h["Authorization"].removeprefix("Bearer "))
    monkeypatch.setattr(account_context,"_current_account_id",0)
    monkeypatch.setattr(account_context,"_current_ledger_uid",None)
    monkeypatch.setattr(account_context,"_current_lifecycle_revision",None)
    supplier,_=api_create_supplier(client,h,name="虚构退货供应商")
    customer,_=api_create_customer(client,h,name="虚构退货客户")
    pid,_=api_create_product(client,h,name="虚构可售退回库存",track_inventory=True)
    wallet=models.BankAccount(account_id=aid,bank_name="虚构公司微信",account_number="000000005602",balance_l4=D(562))
    foreign=models.BankAccount(account_id=other,bank_name="虚构另一账本银行",account_number="000000005603",balance_l4=D(700))
    db.add_all([wallet,foreign])
    db.commit()
    bank_id,foreign_id=wallet.id,foreign.id
    def state():
        db.expire_all()
        inv=db.query(models.Inventory).filter_by(account_id=aid,product_id=pid).one()
        sizes=tuple(db.query(m).count() for m in (models.SaleOrder,SaleReturn,models.Receipt,models.BankTransaction,
               models.Payment,models.Invoice,AccountMove,AccountMoveLine,models.StockMove,models.OperationLog))
        return sizes,(inv.quantity_l4,inv.average_cost_l4,inv.total_value_l4),(
            db.get(models.BankAccount,bank_id).balance_l4,db.get(models.BankAccount,foreign_id).balance_l4)
    def journal(source,source_id,when):
        move=db.query(AccountMove).filter_by(source_type=source,source_id=source_id,state="posted").one()
        assert move.date_l1==when
        amounts=defaultdict(lambda:[D(0),D(0)])
        for row,code in db.query(AccountMoveLine,LedgerAccount.code).join(LedgerAccount).filter(AccountMoveLine.move_id==move.id):
            amounts[code][0]+=row.debit_l2 or 0
            amounts[code][1]+=row.credit_l2 or 0
        assert sum(x[0] for x in amounts.values())==sum(x[1] for x in amounts.values())>0
        return dict(amounts)
    async def scenario():
        async with create_connected_server_and_client_session(server,raise_exceptions=True) as sdk:
            async def call(name,**kw):
                reply=await sdk.call_tool(name,kw)
                assert not reply.isError,reply.content[0].text
                response=json.loads(reply.content[0].text)
                assert response.get("ok") if name!="get_connection_context" else response.get("identity"),response
                return response
            async def posted(name,**kw):
                before=state()
                p=await call(name,**kw,dry_run=True)
                assert p["dry_run"] and state()==before
                card=await call(name,**kw)
                assert card["status"]=="pending_confirmation" and state()==before
                _approve(client,h,card["confirm_token"])
                assert state()==before
                return await call(name,**kw,confirm_token=card["confirm_token"])
            context=await call("get_connection_context")
            iid=context["identity"]["instance_id"]
            uid=next(book["ledger_uid"] for book in context["accounts"] if book["id"]==aid)
            await call("set_current_account",account_id=aid,instance_id=iid,ledger_uid=uid)
            await call("create_no_invoice_purchase",supplier_id=supplier,business_date="2026-08-26",payment_method="company",
                payment_status="unpaid",purpose="resale",idempotency_key="qa-return-stock",
                items=[dict(product_id=pid,quantity=10,unit_price="100")])
            sale=dict(business_date="2026-08-27",tax_rate="0.13",idempotency_key="qa-return-source",
                      items=[dict(product_id=pid,quantity=1,gross_unit_price="113")])
            sale["customer_id"]=customer
            posted_sale=await call("create_no_invoice_sale",**sale,payment_status="unpaid")
            oid=posted_sale["result"]["data"]["sale_id"]
            original=await call("get_sale_order",order_id=oid)
            assert original["receipt_summary"]=={"net_received":0,"remaining_receivable":113}
            assert journal("sale_order",oid,date(2026,8,27))=={"1122":[113,0],"6001":[0,100],
                            "222101":[0,13],"6401":[100,0],"1405":[0,100]}
            assert state()[1]==(9,100,900)
            periods={'september_only':('2026-09-01','2026-09-15')}
            fields=('opening_balance','current_amount','paid_amount','closing_balance')
            async def statements(label):
                observed={}
                immut=state()
                for key,(start,end) in periods.items():
                    params=dict(party_type='customer',start_date=start,end_date=end)
                    listing=(await call('list_partner_balances',**params))['partner_balances']
                    assert len(listing['items'])<=1
                    row=next(iter(listing['items']),None)
                    if row is not None:
                        assert row['partner_id']==customer and row['partner_name']=='虚构退货客户'
                    else:
                        assert listing['summary']['partner_count']==0 and D(str(listing['summary']['total_closing']))==0
                    hreply=client.get('/api/reconciliations/detail',params={**params,'partner_id':customer},headers=h)
                    assert hreply.status_code==200,hreply.text
                    detail=hreply.json()
                    assert detail['partner_name']=='虚构退货客户'
                    if row is not None:
                        assert D(str(listing['summary']['total_closing']))==D(str(row['closing_balance']))
                    observed[key]=tuple(tuple(D(str(o[f])) for f in fields) if o else None for o in (row,detail))
                    assert state()==immut
                    assert journal('sale_order',oid,date(2026,8,27))=={"1122":[113,0],"6001":[0,100],
                                    "222101":[0,13],"6401":[100,0],"1405":[0,100]}
                return observed
            before=state()
            assert before[2]==(562,700) and before[0][1:6]==(0,0,0,0,0)
            before_statements=await statements('before_9_15_receipt')
            prior={'september_only':((113,0,0,113),)*2}
            assert before_statements==prior,before_statements
            facts=dict(sale_order_id=oid,amount='40',receipt_method='company',receipt_date='2026-09-15',
                       bank_account_id=bank_id,idempotency_key='qa-cross-month-customer-sept40')
            peek=await call('create_receipt',**facts,dry_run=True)
            assert peek['dry_run'] and peek['bank_account_id']==bank_id and state()==before
            # Synthetic user confirms the already received company-bank deposit once.
            posted_receipt=await call('create_receipt',**facts)
            rid=posted_receipt['result']['entity_id']
            after=state()
            receipt=db.get(models.Receipt,rid)
            assert (receipt.account_id,receipt.settled_entity_type,receipt.settled_entity_id,
                    receipt.receipt_date_l1.date(),receipt.amount_l1,receipt.bank_account_id)==(
                    aid,'sale_order',oid,date(2026,9,15),D(40),bank_id)
            flow=db.get(models.BankTransaction,receipt.bank_transaction_id)
            assert (flow.account_id,flow.source_type,flow.source_id,flow.transaction_type,
                    flow.transaction_date_l1.date(),flow.amount_l1,flow.bank_account_id)==(
                    aid,'receipt',rid,'inflow',date(2026,9,15),D(40),bank_id)
            assert after[2]==(602,700) and after[1]==before[1]
            assert after[0]==tuple(n+d for n,d in zip(before[0][:9],(0,0,1,1,0,0,1,2,0)))+after[0][9:]
            assert journal('receipt',rid,date(2026,9,15))=={'1002':[40,0],'1122':[0,40]}
            after_statements=await statements('after_9_15_receipt')
            assert state()==after and journal('receipt',rid,date(2026,9,15))=={'1002':[40,0],'1122':[0,40]}
            order=await call('get_sale_order',order_id=oid)
            assert order['receipt_summary']=={'net_received':40,'remaining_receivable':73}
            report=client.get('/api/finance/reports/trial-balance',params={'date':'2026-09-15'},headers=h)
            assert report.status_code==200,report.text
            trial=report.json()
            by_code={r['code']:(D(str(r['debit'])),D(str(r['credit']))) for r in trial['rows']}
            assert trial['balanced'] and by_code['1002']==(40,0) and by_code['1122']==(113,40),trial
            assert state()==after, 'readback and trial balance must not modify bookkeeping'
            # 九月区间含 9/15 收款：期初 113（8 月销售未收）、本期收 40、期末 73。
            # 只报「期初 73、本期 0」是把收款倒算进期初（用今天的结清状态回答上月余额）。
            expected={'september_only':((113,0,40,73),)*2}
            assert after_statements==expected,(after_statements,expected)
            async def verify(kind,pid,begin,end,want):
                args=dict(party_type=kind,partner_id=pid,start_date=begin,end_date=end)
                saved=state()
                actual=(await call('get_partner_direct_bank_period',**args))['partner_period']
                reply=client.get('/api/reconciliations/period',params=args,headers=h)
                assert reply.status_code==200,reply.text
                detail=reply.json()
                assert detail['account_id']==aid and detail['instance_id']==iid
                f=('opening_balance','current_amount','actual_settlement','closing_balance')
                for row in (actual,detail):
                    assert row['status']=='verified_direct_bank_only',row
                    assert row['account_id']==aid and row['instance_id']==iid, row
                    assert tuple(D(str(row[k])) for k in f)==want,row
                assert state()==saved
            await verify('customer',customer,'2026-09-01','2026-09-15',(113,0,40,73))
            await verify('customer',customer,'2026-09-01','2026-09-14',(113,0,0,113))
            buy=db.query(models.PurchaseOrder).filter_by(account_id=aid).one()
            pay=dict(payment_type='purchase', related_entity_type='purchase_order', related_entity_id=buy.id, withholding_tax_amount='0', amount='60',payment_method='company',
                     payment_date='2026-09-15',bank_account_id=bank_id,idempotency_key='qa-boundary-pay60')
            await call('create_payment',**pay)
            await verify('supplier',supplier,'2026-09-01','2026-09-15',(1000,0,60,940))
            await verify('supplier',supplier,'2026-09-16','2026-09-16',(940,0,0,940))
            recent=state()
            unproven=dict(party_type='customer',partner_id=customer,
                          start_date='2026-08-01',end_date='2026-08-25')
            proof=(await call('get_partner_direct_bank_period',**unproven))['partner_period']
            web=client.get('/api/reconciliations/period',params=unproven,headers=h)
            assert web.status_code==200 and web.json()==proof
            assert proof['status']=='needs_review'
            assert proof['account_id']==aid and proof['instance_id']==iid
            assert all(proof[k] is None for k in ('opening_balance','current_amount','actual_settlement','closing_balance'))
            assert state()==recent
    run(scenario())
