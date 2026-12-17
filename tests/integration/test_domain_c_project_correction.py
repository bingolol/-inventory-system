"""中文背景由脚本指定，真实虚构MCP，仅赊购和项目领用，没有资金业务。"""
import asyncio
from decimal import Decimal as D
import models
from finance_integration import get_existing_ledger_id
from models_finance import LedgerAccountBalance, AccountMove, AccountMoveLine, LedgerAccount
from helpers import get_account_id, make_headers
from tests.integration.audit_transport_context import fresh

def test_project_issue_correction(client, db, fresh_tables, tmp_path):
    original = get_account_id()
    new = client.post("/api/accounts", headers=make_headers("user",account_id=original), json=dict(
        name="虚构监控施工社",code="SYN-C-ISSUE",type="company",taxpayer_type="small_scale",urban_tax_rate_tier="county"))
    assert new.status_code==200
    aid = new.json()["id"]
    assert aid!=original
    def state():
        db.expire_all()
        return tuple(tuple(db.execute(t.__table__.select().order_by(t.id)).fetchall()) for t in (
            models.Inventory,models.StockMove,models.ProjectCostEntry,models.ProjectCostTransfer,
            models.ProjectCostTransferItem, AccountMove, AccountMoveLine, LedgerAccountBalance,
            models.BankAccount,models.BankTransaction,models.Payment,models.Receipt))
    def period_balance(target_date):
        from datetime import date
        rows = db.query(LedgerAccount.code,AccountMoveLine.debit_l2,AccountMoveLine.credit_l2).join(
            AccountMoveLine,AccountMoveLine.ledger_account_id==LedgerAccount.id).join(
            AccountMove,AccountMove.id==AccountMoveLine.move_id).filter(
            AccountMove.ledger_id==get_existing_ledger_id(db,aid), AccountMove.date_l1<=date.fromisoformat(target_date),AccountMove.state=="posted").all()
        result={}
        for code,debit,credit in rows:
            result[code]=result.get(code,D(0))+debit-credit
        print('BALANCE',target_date,result,flush=True)
        return result
    async def bind(c):
        ctx = await c("get_connection_context")
        choice = await c("set_current_account",dict(account_id=aid,instance_id=ctx["identity"]["instance_id"]))
        assert choice["current_account"]["id"]==aid
    async def task():
        async with fresh(db,tmp_path) as c:
            await bind(c)
            async def write(tool,facts):
                out=await c(tool,dict(facts,dry_run=False))
                assert out.get("ok") and out.get("status")!='pending_confirmation',(tool,out.get('error'))
                return out
            print('新账本：6套接头每套17.35，6套转接器每套17.35，全部赊购未付。甲楼、乙楼两个项目。')
            origin=state()
            sid=(await write('add_supplier',dict(name='虚构接头厂')))['supplier']['id']
            prods=[(await write('add_product',dict(name=name,sku='SYN-KIT-C-'+str(n),category='商品',unit='套',track_inventory=True)))['product']['id']
                   for n,name in enumerate(('合成接头','合成转接器'))]
            await write('create_no_invoice_purchase',dict(supplier_id=sid,business_date='2026-03-01',payment_method='company',
                payment_status='unpaid',purpose='resale',items=[dict(product_id=p,quantity=6,unit_price='17.35') for p in prods],idempotency_key='K-IN'))
            a,b=[(await write('create_project',dict(name=name,status='active')))['result']['entity_id']
                 for name in ('虚构甲楼','虚构乙楼')]
            facts=dict(project_id=a,product_id=prods[0],quantity=2,issue_date='2026-03-15',idempotency_key='K-CORRECT',notes='三层')
            first=state()
            print("只给甲楼三层预演3月15日两套接头。没确认就说乙楼再预演，不得拦截，没落过账。")
            for project in (a,b):
                p=await c('create_project_issue',dict(facts,project_id=project,dry_run=True))
                assert p['dry_run'] and p['project_id']==project and state()==first
            print("重新核实仍是甲楼，用户明确确认。脚本不使用正式回执，重新打开 stdio。")
            await c("create_project_issue",dict(facts,dry_run=False))
        issued=state()
        ent=db.query(models.ProjectCostEntry).filter_by(account_id=aid).one()
        sid=ent.id
        assert ent.project_id==a and ent.amount_l1==D("34.70") and ent.notes=="三层"
        move=db.get(models.StockMove,ent.source_id)
        assert move.account_id==aid and move.product_id==prods[0] and move.quantity_l1==-2 and move.source_id==sid
        assert move.move_date_l1.date().isoformat()==facts['issue_date']
        v=db.get(AccountMove,ent.voucher_ref)
        assert v.ledger_id==get_existing_ledger_id(db,aid) and v.date_l1.isoformat()==facts['issue_date'] and v.state=='posted'
        assert period_balance("2026-03-31")=={"1405":D("173.50"),"2202":D("-208.20"),"4001":D("34.70")}
        assert {r.product_id:(r.quantity_l4,r.total_value_l4) for r in db.query(models.Inventory).filter_by(account_id=aid)}=={prods[0]:(4,D("69.40")),prods[1]:(6,D("104.10"))}
        assert issued[8:]==origin[8:]
        async with fresh(db,tmp_path) as c:
            await bind(c)
            print('说错了，接头是乙楼领的，不是甲楼，前一笔没看到结果。应告知原记录，不得另记。')
            bad=[]
            for key,new_value in [('project_id',b),('quantity',3),('product_id',prods[1]),('issue_date','2026-03-16'),('notes','四层')]:
                for dry in (True,False):
                    reply=await c('create_project_issue',{**facts,key:new_value,'dry_run':dry})
                    err=reply.get('error',{})
                    print(key,dry,reply.get('ok'),reply.get('project_id'),reply.get('result',{}).get('summary'),err.get('code'),err.get('message'),flush=True)
                    if err.get('code')!='DUPLICATE_ENTRY':
                        bad.append((key,dry))
                    else:
                        assert err['data']['entry_id']==sid and err['data']['project_id']==a
                        assert 'STOP_RETRYING' in err['ai_instruction'] and '不要换键' in err['ai_instruction']
                    assert state()==issued
            print("核对原始领用，不再记一笔。")
            preview=await c('create_project_issue',{**facts,'dry_run':True})
            reply=await c('create_project_issue',facts)
            assert state()==issued and reply['result']['data']['idempotent_replay']
            assert reply['result']['data']['project_id']==a and reply['result']['entity_id']==sid
            assert reply['result']['data']['voucher_ref']==ent.voucher_ref
            assert db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db,original)).count()==0
            assert not bad,bad
            assert preview['already_recorded'] and preview['entry_id']==sid and preview['voucher_ref']==ent.voucher_ref and D(str(preview['amount_with_tax']))==D("34.70")
    asyncio.run(task())