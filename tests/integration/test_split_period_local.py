"""Existing posted synthetic receipt and two original receivable balances."""
from asyncio import run
from datetime import date, datetime
from decimal import Decimal as D
import json

from tests.integration.audit_transport_context import fresh
from engine_bank import BankEngine
from enums import FlowBusinessKind
from factories import ensure_default_account
from helpers import get_account_id
from finance_integration import get_existing_ledger_id
import models
from models_finance import AccountMove,AccountMoveLine,AccountPartialReconcile,LedgerAccount
from services.receivable_reconciliation_plan import build_receipt_reconciliation_plan
from tests.integration.test_atomic_no_invoice_receipt import setup, _approve  # noqa: F401 - pytest fixture，导入即注册

def test_confirmed_two_orders_against_one_existing_receipt(client,db,setup,tmp_path):
    base,h,other=setup
    aid=get_account_id()
    bid=base['bank_account_id']
    ensure_default_account(db,account_id=aid,taxpayer_type='general',identity='confirmed')
    db.commit()
    def lines(move):
        return db.query(LedgerAccount.code,AccountMoveLine.debit_l2,AccountMoveLine.credit_l2).join(
            AccountMoveLine,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
            AccountMoveLine.move_id==move.id).all()
    async def scenario():
        async with fresh(db, tmp_path) as stdio_call:
            async def call(name,**kw):
                x=await stdio_call(name,kw)
                assert x.get('ok') or (name=='get_connection_context' and x.get('identity')),x
                return x
            context=await call('get_connection_context')
            identity=context['identity']['instance_id']
            uid=next(book['ledger_uid'] for book in context['accounts'] if book['id']==aid)
            await call('set_current_account',account_id=aid,instance_id=identity,ledger_uid=uid)
            ids=[]
            for n in (1,2):
                details={**base['sale'],'idempotency_key':f'fixture-split-old-sale-{n}',
                         'business_date':f'2026-09-{10+n:02d}','payment_status':'unpaid','tax_rate':'0.13',
                         'items':[{**base['sale']['items'][0],'gross_unit_price':'113'}]}
                ids.append((await call('create_no_invoice_sale',**details))['result']['data']['sale_id'])
            lid=get_existing_ledger_id(db,aid)
            original=[db.query(AccountMove).filter_by(ledger_id=lid,source_type='sale_order',source_id=i,state='posted').one() for i in ids]
            accounts={i:db.query(LedgerAccount).filter_by(ledger_id=lid,code=i).one() for i in ('1002','1122')}
            debits=[db.query(AccountMoveLine).filter_by(move_id=m.id,ledger_account_id=accounts['1122'].id).one() for m in original]
            assert all(l.debit_l2==D(113) and l.amount_residual_l2==D(113) for l in debits)
            assert db.get(models.BankAccount,bid).balance_l4==0
            # Historical fixture: import *existing already-posted* receipt and its ledger lines and one real synthetic bank flow.
            # There is no second incoming amount recorded by the operation under test.
            r=models.Receipt(account_id=aid,receipt_type='sale',settled_entity_type='sale_order',settled_entity_id=ids[0],
                    amount_l1=D(170),receipt_method='company',receipt_date_l1=datetime(2026,9,15),bank_account_id=bid,
                    description='虚构已存在唯一收款，回单分拆依据A113/B57')
            db.add(r)
            db.flush()
            flow=BankEngine(db,aid).record_transaction(bid,'inflow',D(170),datetime(2026,9,15),
                      business_kind=FlowBusinessKind.PAYMENT_RECEIPT,source_type='receipt',source_id=r.id)
            r.bank_transaction_id=flow.id
            move=AccountMove(ledger_id=lid,move_type='receipt',name='EXISTING-SYNTHETIC-SPLIT',
                       date_l1=date(2026,9,15),state="draft",source_type='receipt',source_id=r.id,amount_total_l2=D(170))
            db.add(move)
            db.flush()
            bank_line=AccountMoveLine(move_id=move.id,ledger_account_id=accounts['1002'].id,debit_l2=D(170),credit_l2=D(0))
            credit=AccountMoveLine(move_id=move.id,ledger_account_id=accounts['1122'].id,debit_l2=D(0),credit_l2=D(170),
                    amount_residual_l2=D(170),partner_id=base['sale']['customer_id'],partner_type='customer')
            db.add_all([bank_line,credit])
            db.flush()
            move.state = "posted"
            db.commit()
            def nonmatch():
                db.expire_all()
                assert (flow.account_id,flow.bank_account_id,flow.source_type,flow.source_id,flow.transaction_type,
                        flow.amount_l1,flow.transaction_date_l1.date())==(aid,bid,'receipt',r.id,'inflow',D(170),date(2026,9,15))
                assert (r.account_id,r.settled_entity_id,r.bank_transaction_id)==(aid,ids[0],flow.id)
                return (tuple(db.query(m).count() for m in (models.SaleOrder,models.Receipt,models.Payment,
                        models.BankTransaction,AccountMove,AccountMoveLine)),
                    tuple(db.get(models.BankAccount,x).balance_l4 for x in (bid,other)),
                    tuple(tuple(sorted(lines(m))) for m in (*original,move)))
            before=nonmatch()
            assert before[0][:4]==(2,1,0,1) and before[1]==(D(170),D(0))
            assert before[2][-1]==(('1002',D(170),D(0)),('1122',D(0),D(170)))
            matches=db.query(AccountPartialReconcile).filter_by(ledger_id=lid)
            assert matches.count()==0
            async def period(day):
                f=dict(party_type='customer',partner_id=base['sale']['customer_id'],start_date=day,end_date=day)
                response=client.get('/api/reconciliations/period',params=f,headers=h)
                assert response.status_code==200,response.text
                result=response.json()
                m=(await call('get_partner_direct_bank_period',**f))['partner_period']
                assert all(m[k]==result[k] for k in ('status','actual_settlement','opening_balance','closing_balance'))
                return result
            unmatched=await period('2026-09-15')
            assert unmatched['status']=='needs_review' and unmatched['actual_settlement'] is None
            day='2026-09-15'
            rplan=client.get('/api/finance/receivable-reconciliation/plan',params=dict(as_of=day),headers=h)
            assert rplan.status_code==200,rplan.text
            plan=rplan.json()
            [receipt_plan]=[row for row in plan['receipts'] if row['receipt_id']==r.id]
            assert [(a['sale_order_id'],D(str(a['amount']))) for a in receipt_plan['allocations']]==list(zip(ids,[D(113),D(57)]))
            assert nonmatch()==before
            def request(desired):
                return [dict(receipt_id=r.id,sale_order_id=i,candidate_move_id=m.id,amount=str(v),
                         action='confirm',confirmed_by='虚构核对人',confirmed_at='2026-09-15T12:00:00',
                         evidence=f'虚构原始回单指向该原单金额{v}') for i,m,v in zip(ids,original,desired)]
            # An alternative *check only* allocation must be surfaced as mismatched, never committed.
            alternate=build_receipt_reconciliation_plan(db,lid,as_of=date.fromisoformat(day),confirmations=request([100,70]))
            [check]=[p for p in alternate.receipts if p.receipt_id==r.id]
            assert all('确认金额与建议金额不一致' in n for n in check.notes if '确认金额' in n)
            assert len([n for n in check.notes if '确认金额与建议金额不一致' in n])==2
            assert all(a.status!='confirmed' for a in check.allocations)
            assert matches.count()==0 and nonmatch()==before
            facts=dict(as_of=day,plan_hash=plan['plan_hash'],confirmations=request([113,57]))
            preview=await call('apply_receivable_reconciliation',**facts,dry_run=True)
            assert preview['dry_run'] and matches.count()==0 and nonmatch()==before
            # Explicit, evidence-based simulated confirmation of both target allocations already in the GET plan.
            card=await call('apply_receivable_reconciliation',**facts)
            assert card['status']=='pending_confirmation' and matches.count()==0 and nonmatch()==before,card
            token=card['confirm_token']
            waiting=await call('apply_receivable_reconciliation',**facts,confirm_token=token)
            assert waiting['confirm_token']==token and waiting['status']=='pending_confirmation'
            assert matches.count()==0 and nonmatch()==before
            _approve(client,h,token)
            assert matches.count()==0 and nonmatch()==before
            done=await call('apply_receivable_reconciliation',**facts,confirm_token=token)
            db.expire_all()
            assert done['result']['data']['created_count']==2,done
            rows=matches.order_by(AccountPartialReconcile.debit_move_id).all()
            assert [(x.debit_move_id,x.credit_move_id,x.amount_l2) for x in rows]==[
                (debits[0].id,credit.id,D(113)),(debits[1].id,credit.id,D(57))]
            assert (debits[0].amount_residual_l2,debits[1].amount_residual_l2,credit.amount_residual_l2)==(D(0),D(56),D(0))
            audit=db.query(models.OperationLog).filter_by(account_id=aid,entity_type='receipt',entity_id=r.id,operation='reconcile').all()
            assert len(audit)==2
            assert {(x['sale_order_id'],D(x['amount']),x['reconcile_record_id']) for x in map(lambda z:json.loads(z.detail),audit)}=={
                (ids[0],D(113),rows[0].id),(ids[1],D(57),rows[1].id)}
            assert nonmatch()==before
            replay=await call('apply_receivable_reconciliation',**facts)
            assert replay['result']['_idempotent'] is True and replay['result']['data']['created_count']==0
            assert replay['result']['data']['existing_record_ids']==sorted(x.id for x in rows)
            db.expire_all()
            assert matches.count()==2 and nonmatch()==before
            assert db.query(models.OperationLog).filter_by(account_id=aid,entity_type='receipt',entity_id=r.id,operation='reconcile').count()==2
            old=await period('2026-09-13')
            assert (old['opening_balance'],old['actual_settlement'],old['closing_balance'])==(226,0,226)
            current=await period('2026-09-15')
            assert (current['status'],current['opening_balance'],current['actual_settlement'],current['closing_balance'])==('verified_bank_split_only',226,170,56)
            assert [a['allocated_amount'] for a in current['verified_allocations'][0]['allocations']]==['113.00','57.00']
            assert nonmatch()==before and matches.count()==2
            # Document receipts display and confirm audit are different products surfaces; record, don't conflate.
            observed=[]
            for i in ids:
                sale=await call('get_sale_order',order_id=i)
                observed.append(dict(order=i,receipt_summary=sale['receipt_summary'],receipt_ids=[j['id'] for j in sale['receipts']]))
                assert nonmatch()==before
    run(scenario())
