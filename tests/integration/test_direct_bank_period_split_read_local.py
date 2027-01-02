"""Existing posted synthetic receipt and two original receivable balances."""
from asyncio import run
from datetime import date, datetime
from decimal import Decimal as D
import json
import pytest

from mcp.shared.memory import create_connected_server_and_client_session
from engine_bank import BankEngine
from engine_receivable import ReceivableEngine
from enums import FlowBusinessKind
from factories import ensure_default_account
from helpers import get_account_id
from finance_integration import get_existing_ledger_id
from mcp_server.server import server
import models
from models_finance import AccountMove,AccountMoveLine,AccountPartialReconcile,LedgerAccount
from services.receivable_reconciliation_plan import build_receipt_reconciliation_plan
from tests.integration.test_atomic_no_invoice_receipt import setup, _approve  # noqa: F401 - pytest fixture，导入即注册
from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot

@pytest.mark.parametrize("proof_mode", ["on_time", "after_cutoff", "unvouched"])
def test_confirmed_two_orders_against_one_existing_receipt(client,db,setup,proof_mode):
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
        async with create_connected_server_and_client_session(server,raise_exceptions=True) as sdk:
            async def call(name,**kw):
                r=await sdk.call_tool(name,kw)
                assert not r.isError,r
                x=json.loads(r.content[0].text)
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
            day='2026-09-15'
            rplan=client.get('/api/finance/receivable-reconciliation/plan',params=dict(as_of=day),headers=h)
            assert rplan.status_code==200,rplan.text
            plan=rplan.json()
            [receipt_plan]=[row for row in plan['receipts'] if row['receipt_id']==r.id]
            assert [(a['sale_order_id'],D(str(a['amount']))) for a in receipt_plan['allocations']]==list(zip(ids,[D(113),D(57)]))
            assert nonmatch()==before
            def request(desired):
                return [dict(receipt_id=r.id,sale_order_id=i,candidate_move_id=m.id,amount=str(v),
                         action='confirm',confirmed_by='虚构核对人',
                         confirmed_at='2026-09-15T16:05:00Z' if proof_mode == 'after_cutoff' and i == ids[1]
                                      else '2026-09-15T12:00:00',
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
            if proof_mode == 'unvouched':
                # Historical synthetic data: the edges exist, but there is no dated, itemized confirmation to trust.
                for debit, value in zip(debits, (D(113), D(57))):
                    ReceivableEngine(db).reconcile(lid,debit.id,credit.id,value)
                db.commit()
            else:
                card=await call('apply_receivable_reconciliation',**facts)
                assert card['status']=='pending_confirmation' and matches.count()==0 and nonmatch()==before,card
                token=card['confirm_token']
                waiting=await call('apply_receivable_reconciliation',**facts,confirm_token=token)
                assert waiting['confirm_token']==token and waiting['status']=='pending_confirmation'
                assert matches.count()==0 and nonmatch()==before
                _approve(client,h,token)
                assert matches.count()==0 and nonmatch()==before
                done=await call('apply_receivable_reconciliation',**facts,confirm_token=token)
                assert done['result']['data']['created_count']==2,done
            db.expire_all()
            rows=matches.order_by(AccountPartialReconcile.debit_move_id).all()
            assert [(x.debit_move_id,x.credit_move_id,x.amount_l2) for x in rows]==[
                (debits[0].id,credit.id,D(113)),(debits[1].id,credit.id,D(57))]
            assert (debits[0].amount_residual_l2,debits[1].amount_residual_l2,credit.amount_residual_l2)==(D(0),D(56),D(0))
            audit=db.query(models.OperationLog).filter_by(account_id=aid,entity_type='receipt',entity_id=r.id,operation='reconcile').all()
            assert len(audit)==(0 if proof_mode == 'unvouched' else 2)
            if audit:
                assert {(x['sale_order_id'],D(x['amount']),x['reconcile_record_id']) for x in map(lambda z:json.loads(z.detail),audit)}=={
                    (ids[0],D(113),rows[0].id),(ids[1],D(57),rows[1].id)}
            assert nonmatch()==before
            receipts_before = [(x.id, x.debit_move_id, x.credit_move_id, x.amount_l2) for x in rows]
            residual_before = (debits[0].amount_residual_l2,debits[1].amount_residual_l2,credit.amount_residual_l2)
            audit_before = len(audit)
            if proof_mode == 'unvouched':
                # Historical edges without durable audited confirmation cannot masquerade as a successful replay.
                rejected = await sdk.call_tool('apply_receivable_reconciliation', facts)
                assert rejected.isError and json.loads(rejected.content[0].text)['error']['code']=='VALIDATION_ERROR',rejected
            else:
                replay=await call('apply_receivable_reconciliation',**facts)
                assert replay['result']['_idempotent'] is True
                assert replay['result']['data']['created_count']==0
                assert replay['result']['data']['existing_record_ids']==sorted(x.id for x in rows)
                changed={**facts,'confirmations':[dict(entry) for entry in facts['confirmations']]}
                changed['confirmations'][0]['evidence']='与原批准不同的依据'
                denied=await sdk.call_tool('apply_receivable_reconciliation',changed)
                assert denied.isError and json.loads(denied.content[0].text)['error']['code']=='VALIDATION_ERROR',denied
            # The same original receipt is neither a proof for another ledger nor for an invalid login.
            different = _new(client, f'g30-apply-other-{proof_mode}')
            foreign = _scoped(client,'POST','/api/finance/receivable-reconciliation/apply',different,json=facts)
            assert foreign.status_code in (409,422) and foreign.json()['error']['code']=='VALIDATION_ERROR',foreign.text
            unauth = client.post('/api/finance/receivable-reconciliation/apply',headers={**h,'Authorization':'Bearer invalid-synthetic-token'},json=facts)
            assert unauth.status_code==401,unauth.text
            db.expire_all()
            assert [(x.id,x.debit_move_id,x.credit_move_id,x.amount_l2) for x in matches.order_by(AccountPartialReconcile.debit_move_id).all()]==receipts_before
            assert (debits[0].amount_residual_l2,debits[1].amount_residual_l2,credit.amount_residual_l2)==residual_before
            assert db.query(models.OperationLog).filter_by(account_id=aid,entity_type='receipt',entity_id=r.id,operation='reconcile').count()==audit_before
            assert nonmatch()==before
            cols=('opening_balance','current_amount','actual_settlement','closing_balance')
            async def period(start,end):
                args=dict(party_type='customer',partner_id=base['sale']['customer_id'],start_date=start,end_date=end)
                data=(await call('get_partner_direct_bank_period',**args))['partner_period']
                web=client.get('/api/reconciliations/period',params=args,headers=h)
                assert web.status_code==200 and web.json()==data
                assert data['account_id']==aid and nonmatch()==before and matches.count()==2
                return data
            old=await period('2026-09-13','2026-09-13')
            assert old['status']=='verified_direct_bank_only' and tuple(old[k] for k in cols)==(226,0,0,226)
            result=await period('2026-09-15','2026-09-15')
            if proof_mode == 'on_time':
                assert result['status']=='verified_bank_split_only'
                assert tuple(result[k] for k in cols)==(226,0,170,56)
                [split]=result['verified_allocations']
                assert (split['receipt_id'],split['bank_transaction_id'],split['one_actual_receipt'],split['in_period'])==(
                    r.id,flow.id,'170.00',True)
                assert [(a['sale_order_id'],a['allocated_amount']) for a in split['allocations']]==[
                    (ids[0],'113.00'),(ids[1],'57.00')]
                assert await period('2026-09-15','2026-09-15')==result
            else:
                assert result['status']=='needs_review' and result['reason']=='unverified_or_cross_order_allocation'
                assert tuple(result[k] for k in cols)==(None,None,None,None)
                assert 'verified_allocations' not in result
            later=await period('2026-09-16','2026-09-16')
            if proof_mode != 'unvouched':
                assert later['status']=='verified_bank_split_only'
                assert tuple(later[k] for k in cols)==(56,0,0,56)
                assert not later['verified_allocations'][0]['in_period']
            else:
                assert later['status']=='needs_review' and tuple(later[k] for k in cols)==(None,None,None,None)
            # Document receipts display and confirm audit are different products surfaces; record, don't conflate.
            observed=[]
            for i in ids:
                sale=await call('get_sale_order',order_id=i)
                observed.append(dict(order=i,receipt_summary=sale['receipt_summary'],receipt_ids=[j['id'] for j in sale['receipts']]))
                assert nonmatch()==before
            # Revert must have its own approval path, not reuse the original apply approval.
            revert_facts = dict(record_ids=sorted(x.id for x in rows),
                                reason="合成用户核对原关系后明确要求回退", plan_hash=facts["plan_hash"])
            revert_path = "/api/finance/receivable-reconciliation/revert"

            def pending_tokens():
                response = client.get("/api/confirm/pending", headers=h)
                assert response.status_code == 200, response.text
                return {item["confirm_token"] for item in response.json()["pending"]}

            def physical_business():
                # The approval's durable insert/consume and genuine denied-attempt auth audit
                # are not bookkeeping. All other tables, including operation_logs, are checked.
                db.rollback()
                return _physical_snapshot(db.get_bind(), omit=("pending_confirms", "pending_command_confirms",
                    "auth_audit_logs", "user_tokens"))

            prior_tokens = pending_tokens()
            before_revert = physical_business()  # authenticated read setup complete
            if proof_mode == "unvouched":
                denied = await sdk.call_tool("revert_receivable_reconciliation", revert_facts)
                assert denied.isError, denied
                assert json.loads(denied.content[0].text)["error"]["code"] == "VALIDATION_ERROR"
                denied_web = client.post(revert_path, headers=h, json=revert_facts)
                assert denied_web.status_code == 422 and denied_web.json()["error"]["code"] == "VALIDATION_ERROR"
                assert pending_tokens() == prior_tokens
                assert physical_business() == before_revert
            else:
                # Same original relations, exact amount and real dates visible on a read-only preview.
                preview = await call("revert_receivable_reconciliation", **revert_facts, dry_run=True)
                assert preview["dry_run"] and not preview["original_already_reverted"]
                assert {(pair["sale_order_id"], D(pair["amount"]), pair["reconciliation_record_id"])
                        for pair in preview["actual_pairs"]} == {
                    (ids[0], D(113), rows[0].id), (ids[1], D(57), rows[1].id)}
                assert pending_tokens() == prior_tokens and physical_business() == before_revert

                bad_hash = ("a" if facts["plan_hash"][0] != "a" else "b") + facts["plan_hash"][1:]
                denied = await sdk.call_tool("revert_receivable_reconciliation",
                                            {**revert_facts, "plan_hash": bad_hash})
                assert denied.isError and json.loads(denied.content[0].text)["error"]["code"] == "VALIDATION_ERROR"
                denied = await sdk.call_tool("revert_receivable_reconciliation",
                                            {**revert_facts, "record_ids": [rows[0].id, 999999]})
                assert denied.isError and json.loads(denied.content[0].text)["error"]["code"] == "VALIDATION_ERROR"
                cross = _scoped(client, "POST", revert_path, different, json=revert_facts)
                assert cross.status_code == 422 and cross.json()["error"]["code"] == "VALIDATION_ERROR", cross.text
                unauth = client.post(revert_path, headers={**h, "Authorization": "Bearer invalid-synthetic-token"},
                                     json=revert_facts)
                assert unauth.status_code == 401, unauth.text
                assert pending_tokens() == prior_tokens and physical_business() == before_revert

                initial = await call("revert_receivable_reconciliation", **revert_facts)
                assert initial["status"] == "pending_confirmation", initial
                revert_token = initial["confirm_token"]
                assert revert_token not in prior_tokens and pending_tokens() == prior_tokens | {revert_token}
                assert physical_business() == before_revert
                waiting = await call("revert_receivable_reconciliation", **revert_facts, confirm_token=revert_token)
                assert (waiting["status"], waiting["confirm_token"]) == ("pending_confirmation", revert_token)
                assert physical_business() == before_revert
                _approve(client, h, revert_token)
                assert physical_business() == before_revert
                done_revert = await call("revert_receivable_reconciliation", **revert_facts,
                                         confirm_token=revert_token)
                assert done_revert["result"]["_idempotent"] is False
                assert done_revert["result"]["data"]["reverted_count"] == 2
                assert sorted(done_revert["result"]["data"]["record_ids"]) == revert_facts["record_ids"]
                db.expire_all()
                assert matches.count() == 0
                assert (debits[0].amount_residual_l2, debits[1].amount_residual_l2, credit.amount_residual_l2) == (
                    D(113), D(113), D(170))
                assert nonmatch() == before
                revert_audits = db.query(models.OperationLog).filter_by(account_id=aid, entity_type="receipt",
                                                                       entity_id=r.id, operation="unreconcile").all()
                assert len(revert_audits) == 2
                for item in revert_audits:
                    detail = json.loads(item.detail)
                    assert detail["reason"] == revert_facts["reason"] and detail["plan_hash"] == facts["plan_hash"]
                    assert item.business_source == {"source": "receivable_reconciliation_revert",
                                                   "plan_hash": facts["plan_hash"]}
                assert {json.loads(item.detail)["reconcile_record_id"] for item in revert_audits} == set(revert_facts["record_ids"])
                after_revert = physical_business()
                modified_tables = {table for (table, old_rows), (_, new_rows) in zip(before_revert, after_revert)
                                   if old_rows != new_rows}
                assert modified_tables == {"account_move_lines", "account_partial_reconciles", "operation_logs"}
                assert pending_tokens() == prior_tokens

                replay = await call("revert_receivable_reconciliation", **revert_facts)
                assert replay["result"]["_idempotent"] is True
                assert replay["result"]["data"]["reverted_count"] == 0
                assert replay["result"]["data"]["record_ids"] == []
                assert replay["result"]["data"]["reason"] == revert_facts["reason"]
                assert pending_tokens() == prior_tokens and physical_business() == after_revert
                denied = await sdk.call_tool("apply_receivable_reconciliation", facts)
                assert denied.isError and json.loads(denied.content[0].text)["error"]["code"] == "VALIDATION_ERROR"
                cross = _scoped(client, "POST", revert_path, different, json=revert_facts)
                assert cross.status_code == 422 and cross.json()["error"]["code"] == "VALIDATION_ERROR", cross.text
                assert pending_tokens() == prior_tokens and physical_business() == after_revert
    run(scenario())
