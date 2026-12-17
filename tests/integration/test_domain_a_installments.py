"""A / joint 8,15,21. Synthetic Chinese turns routed by human test agent, not a desktop language-model replay.
Expected before reading replies:
Aug 27: 1 toner 113 incl. 13%, sales net 100 tax 13, cost 100;
Sep 30: bank A +40.01 against that sale, remaining 72.99;
Oct 1: bank B +72.99 against that sale, remaining 0; historical September does not change.
"""
from asyncio import run
from datetime import date
from decimal import Decimal as D
import json

from mcp.shared.memory import create_connected_server_and_client_session
from commands import confirmation
from factories import api_create_customer, api_create_product, api_create_supplier, ensure_default_account
from helpers import get_account_id, make_headers
from finance_integration import get_existing_ledger_id
from mcp_server.server import server
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
import models

def money(value):
    return D(str(value))

def test_two_actual_installments_and_reopen_september(client, db, fresh_tables):
    aid=get_account_id()
    aux=aid+91
    ensure_default_account(db,account_id=aid,taxpayer_type='general',identity='confirmed')
    ensure_default_account(db,account_id=aux,code='test-aux-receipt',name='虚构乙账',taxpayer_type='general',identity='confirmed')
    h=make_headers('user',account_id=aid)
    aux_headers=make_headers('user',account_id=aux)
    alias='模拟同名维修客户'
    c1,_=api_create_customer(client,h,name=alias)
    c2,_=api_create_customer(client,aux_headers,name=alias)
    vendor,_=api_create_supplier(client,h,name='模拟耗材进货方')
    pid,_=api_create_product(client,h,name='模拟黑色硒鼓',track_inventory=True)
    def account(book,name,num,balance):
        b=models.BankAccount(account_id=book,bank_name=name,account_number=num,balance_l4=D(balance))
        db.add(b)
        db.flush()
        return b.id
    a=account(aid,'模拟公司微信','0000001101',562)
    b=account(aid,'模拟公司基本户','0000001102',700)
    control=account(aux,'模拟公司微信','0000001103',220)
    db.commit()
    ledger=get_existing_ledger_id(db,aid)
    tables=(models.SaleOrder,models.Receipt,models.BankTransaction,AccountMove,AccountMoveLine,
            AccountPartialReconcile,models.Invoice,models.Payment,models.PurchaseOrder,models.StockMove,
            models.Inventory,models.BankAccount,models.OperationLog)
    def snap():
        # Full content of sampled ledger objects, balances, stock, order status and audit rows.
        db.expire_all()
        return tuple(tuple(db.query(*m.__table__.columns).order_by(m.id).all()) for m in tables)
    def balances():
        db.expire_all()
        return tuple(db.get(models.BankAccount,i).balance_l4 for i in (a,b,control))
    def stock():
        db.expire_all()
        s=db.query(models.Inventory).filter_by(account_id=aid,product_id=pid).one()
        return s.quantity_l4,s.average_cost_l4,s.total_value_l4
    def journal(source,doc,day,expected):
        move=db.query(AccountMove).filter_by(ledger_id=ledger,source_type=source,source_id=doc,state='posted').one()
        assert move.date_l1==date.fromisoformat(day)
        rows=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(AccountMoveLine.move_id==move.id).all()
        assert all(x.ledger_id==ledger for _,x in rows)
        lines=sorted((x.code,l.debit_l2 or 0,l.credit_l2 or 0) for l,x in rows)
        assert lines==sorted(expected),lines
        [control_line]=[l for l,x in rows if x.code=='1122']
        assert (control_line.partner_type,control_line.partner_id)==('customer',c1)
        return control_line
    async def go():
        async with create_connected_server_and_client_session(server,raise_exceptions=True) as sdk:
            async def call(tool,**args):
                reply=await sdk.call_tool(tool,args)
                assert not reply.isError,(tool,reply.content[0].text)
                result=json.loads(reply.content[0].text)
                assert result.get('ok') or (tool=='get_connection_context' and 'identity' in result),tool
                return result
            ctx=await call('get_connection_context')
            iid=ctx['identity']['instance_id']
            async def select(book):
                data=await call('set_current_account',account_id=book,instance_id=iid)
                assert data['current_account_id']==book
                assert (await call('get_connection_context'))['current_account']['id']==book
            await select(aid)
            # Setup only: seed a real synthetic original sale. Call the actual registered tools.
            await call('create_no_invoice_purchase',supplier_id=vendor,business_date='2026-08-26',
                       payment_method='company',payment_status='unpaid',purpose='resale',idempotency_key='seed-aug-a',
                       items=[dict(product_id=pid,quantity=10,unit_price='100')])
            doc=await call('create_no_invoice_sale',customer_id=c1,business_date='2026-08-27',
                           tax_rate='0.13',payment_status='unpaid',idempotency_key='seed-toner-aug-a',
                           items=[dict(product_id=pid,quantity=1,gross_unit_price='113')])
            oid=doc['result']['data']['sale_id']
            assert stock()==(9,100,900) and balances()==(562,700,220)
            sale_lines=[('1122',113,0),('6001',0,100),('222101',0,13),('6401',100,0),('1405',0,100)]
            debit=journal('sale_order',oid,'2026-08-27',sale_lines)
            assert debit.amount_residual_l2==113
            baseline=snap()
            # Chinese turn: 甲账，八月客户那笔硒鼓，九月三十号到我微信四十块零一分，先帮我看看。
            [c]=(await call('list_customers',name_like='同名维修'))['customers']
            assert c==dict(id=c1,name=alias)
            [sale]=[s for s in (await call('list_sale_orders'))['sale_orders'] if s['customer_id']==c['id'] and s['sale_date'].startswith('2026-08')]
            clicked=sale['id']
            source=await call('get_sale_order',order_id=clicked)
            assert clicked==oid and source['items'][0]['product_name']=='模拟黑色硒鼓'
            assert source['receipt_summary']=={'net_received':0,'remaining_receivable':113}
            bank={row['bank_name']:row['id'] for row in (await call('list_bank_accounts'))['bank_accounts']}
            assert bank=={'模拟公司微信':a,'模拟公司基本户':b}
            assert (await call('list_receipts',date_from='2026-09-30',date_to='2026-09-30'))['receipts']==[]
            assert (await call('list_bank_transactions',date_from='2026-09-30',date_to='2026-09-30'))['bank_transactions']==[]
            assert snap()==baseline
            print('CN1 前文唯一原单113，问：这40.01元是到公司微信，还是私人微信？未提交。')
            # Negative preview: a missing destination is not permission to choose one.
            one=dict(sale_order_id=clicked,amount='40.01',receipt_method='company',receipt_date='2026-09-30',
                     idempotency_key='real-1-fixture-0930')
            missing=await sdk.call_tool('create_receipt',{**one,'dry_run':True})
            err=json.loads(missing.content[0].text)['error']
            assert missing.isError and err['data']['field']=='bank_account_id' and snap()==baseline
            print('missing-account preview:',err['code'],'zero bookkeeping changes')
            # 公司微信，先别记。确认，就按这个记到八月那张上。
            one['bank_account_id']=bank['模拟公司微信']
            async def collect(facts,want_net,want_remaining,want_bal):
                day=facts['receipt_date']
                paid=money(facts['amount'])
                bid=facts['bank_account_id']
                frozen=snap()
                peek=await call('create_receipt',**facts,dry_run=True)
                assert peek['dry_run'] and money(peek['amount_with_tax'])==paid and peek['bank_account_id']==bid
                assert peek['receipt_date'][:10]==day and peek['related_entity_id']==oid
                assert snap()==frozen
                posted=await call('create_receipt',**facts,dry_run=False)
                rid=posted['result']['entity_id']
                after=snap()
                delta=tuple(len(y)-len(x) for x,y in zip(frozen,after))
                assert delta[:10]==(0,1,1,1,2,1,0,0,0,0),delta
                assert balances()==want_bal and stock()==(9,100,900)
                receipt=db.get(models.Receipt,rid)
                assert (receipt.account_id,receipt.settled_entity_type,receipt.settled_entity_id,
                        receipt.receipt_date_l1.date().isoformat(),receipt.bank_account_id,receipt.amount_l1)==(
                        aid,'sale_order',oid,day,bid,paid)
                flow=db.get(models.BankTransaction,receipt.bank_transaction_id)
                assert (flow.account_id,flow.source_type,flow.source_id,flow.transaction_type,
                        flow.transaction_date_l1.date().isoformat(),flow.amount_l1,flow.bank_account_id)==(
                        aid,'receipt',rid,'inflow',day,paid,bid)
                credit=journal('receipt',rid,day,[('1002',paid,0),('1122',0,paid)])
                edge=db.query(AccountPartialReconcile).filter_by(ledger_id=ledger,credit_move_id=credit.id).one()
                assert (edge.debit_move_id,edge.amount_l2)==(debit.id,paid)
                assert debit.amount_residual_l2==want_remaining and credit.amount_residual_l2==0
                same=await call('get_sale_order',order_id=clicked)
                assert {k:money(v) for k,v in same['receipt_summary'].items()}=={'net_received':want_net,'remaining_receivable':want_remaining}
                assert same['order']['payment_status']==('partial' if want_remaining else 'paid')
                [rr]=(await call('list_receipts',date_from=day,date_to=day))['receipts']
                assert (rr['id'],rr['settled_entity_id'],money(rr['amount']))==(rid,oid,paid)
                [bb]=(await call('list_bank_transactions',date_from=day,date_to=day))['bank_transactions']
                assert (bb['source_type'],bb['source_id'],bb['bank_account_id'],bb['transaction_type'],money(bb['amount']))==('receipt',rid,bid,'inflow',paid)
                [mm]=(await call('list_journal_entries',date_from=day,date_to=day,source_model='receipt'))['entries']
                assert (mm['source_id'],mm['date'],mm['state'])==(rid,day,'posted')
                assert sorted((r['account_code'],money(r['debit']),money(r['credit'])) for r in mm['lines'])==[('1002',paid,0),('1122',0,paid)]
                assert snap()==after
                settled=await call('create_receipt',**facts,dry_run=True)
                assert settled['receipt_id']==rid and settled['status']=='already_recorded'
                replay=await call('create_receipt',**facts,dry_run=False)
                assert replay['result']['entity_id']==rid and replay['result']['_idempotent']
                assert snap()==after
                print('MCP',day,'到账',paid,'借1002贷1122，已收/余',want_net,want_remaining,'银行A/B/对照',balances(),'预演及重放无新增')
                return rid
            async def view(start,end,want):
                saved=snap()
                args=dict(party_type='customer',partner_id=c['id'],start_date=start,end_date=end)
                direct=(await call('get_partner_direct_bank_period',**args))['partner_period']
                response=client.get('/api/reconciliations/period',headers=h,params=args)
                assert response.status_code==200
                fields=('opening_balance','current_amount','actual_settlement','closing_balance')
                for row in (direct,response.json()):
                    assert row['account_id']==aid and row['instance_id']==iid and row['partner_id']==c1
                    assert row['status']=='verified_direct_bank_only',row.get('reason')
                    assert tuple(money(row[k]) for k in fields)==want
                assert snap()==saved
                print('MCP + HTTP',start,end,tuple(str(money(direct[k])) for k in fields))
                return direct
            f1=await collect(one,D('40.01'),D('72.99'),(D('602.01'),700,220))
            sep=('2026-09-01','2026-09-30',(113,0,D('40.01'),D('72.99')))
            prior=await view(*sep)
            # 同一笔十月一号剩下的72.99也到了，走公司基本户，不是微信，记上。核对后明确确认。
            two=dict(sale_order_id=clicked,amount='72.99',receipt_method='company',receipt_date='2026-10-01',
                     bank_account_id=bank['模拟公司基本户'],idempotency_key='real-2-fixture-1001')
            before=snap()
            assert (await call('get_sale_order',order_id=clicked))['receipt_summary']['remaining_receivable']==72.99
            assert not (await call('list_receipts',date_from='2026-10-01',date_to='2026-10-01'))['receipts']
            assert not (await call('list_bank_transactions',date_from='2026-10-01',date_to='2026-10-01'))['bank_transactions']
            assert snap()==before
            f2=await collect(two,113,0,(D('602.01'),D('772.99'),220))
            assert f1!=f2
            last=snap()
            assert await view(*sep)==prior
            await view('2026-09-01','2026-09-29',(113,0,0,113))
            await view('2026-10-01','2026-10-31',(D('72.99'),0,D('72.99'),0))
            await view('2026-08-27','2026-09-30',(0,113,D('40.01'),D('72.99')))
            await view('2026-08-27','2026-10-01',(0,113,113,0))
            for day,settled in [('2026-09-29',0),('2026-09-30',D('40.01')),('2026-10-01',113)]:
                rep=client.get('/api/finance/reports/trial-balance',params={'date':day},headers=h)
                assert rep.status_code==200
                v=rep.json()
                by={r['code']:(money(r['debit']),money(r['credit'])) for r in v['rows']}
                assert v['balanced'] and by.get('1002',(0,0))==(settled,0) and by['1122']==(113,settled)
                print('HTTP trial control',day,'1002',by.get('1002',(0,0)),'1122',by['1122'])
            assert journal('sale_order',oid,'2026-08-27',sale_lines).amount_residual_l2==0
            await select(aux)
            assert (await call('list_customers',name_like='同名维修'))['customers']==[dict(id=c2,name=alias)]
            assert not (await call('list_sale_orders'))['sale_orders']
            assert not (await call('list_receipts'))['receipts']
            assert not (await call('list_journal_entries'))['entries']
            assert [x['id'] for x in (await call('list_bank_accounts'))['bank_accounts']]==[control]
            check=dict(party_type='customer',partner_id=c2,start_date='2026-09-01',end_date='2026-09-30')
            waiting=(await call('get_partner_direct_bank_period',**check))['partner_period']
            assert waiting['account_id']==aux and waiting['status']=='needs_review'
            assert all(waiting[k] is None for k in ('opening_balance','current_amount','actual_settlement','closing_balance'))
            await select(aid)
            assert await view(*sep)==prior
            assert snap()==last
            print('same customer name in different book -> no ledger evidence, needs review not zero; return original book -> same totals, no change')
            old=await call('list_partner_balances',party_type='customer',start_date='2026-09-01',end_date='2026-09-30')
            guide=(await call('get_tool_map'))['tool_map']
            print('legacy September:',[{k:x[k] for k in ('opening_balance','current_amount','paid_amount','closing_balance')} for x in old['partner_balances']['items']],old['accounting_hint'])
            print('MCP map includes verified detail tool:', 'get_partner_direct_bank_period' in guide)
            assert snap()==last
            assert old['verification_status']=='legacy_unverified'
            assert '空表不代表结清' in old['accounting_hint'] and '跨期不混算' not in old['accounting_hint']
            assert 'get_partner_direct_bank_period' in guide
            # “不是问今天。九月底他们还差多少？” The agent picks the route in the live tool map
            # and reuses the confirmed context. These are test-agent turns, not automated natural language extraction.
            actual_sep=await view(*sep)
            assert (money(actual_sep['opening_balance']),money(actual_sep['actual_settlement']),
                    money(actual_sep['closing_balance']))==(113,D('40.01'),D('72.99'))
            print('CN2 九月底还欠72.99元：上月113元，九月实收40.01元。十月一日才收清。')
            await select(aux)
            aux_read=(await call('get_partner_direct_bank_period',**check))['partner_period']
            assert aux_read['status']=='needs_review' and aux_read['closing_balance'] is None
            print('CN3 乙账同名客户：未找到足够凭证，不能按零或结清回答。')
            await select(aid)
            assert snap()==last
    setting=confirmation._auto_confirm.set(False)
    try:
        run(go())
    finally:
        confirmation._auto_confirm.reset(setting)
