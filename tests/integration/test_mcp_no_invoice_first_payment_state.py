"""新公司无票采购必须把进货与真实付款分开，旧同键回读不改账。"""
import asyncio
from decimal import Decimal as D

import pytest
import models
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, LedgerAccountBalance
from tests.integration.audit_transport_context import fresh


def state(db):
    tables = (models.PurchaseOrder, models.PurchaseItem, models.Inventory, models.StockMove, models.Payment,
              models.BankTransaction, models.BankAccount, models.CashFlowTransaction, models.Invoice,
              AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance)
    db.expire_all()
    return tuple(tuple(tuple(row) for row in db.execute(t.__table__.select().order_by(t.id))) for t in tables)


def basics(client, db):
    aid = get_account_id()
    h = make_headers(account_id=aid)
    sid, _ = api_create_supplier(client, h, name="虚构配件供货方")
    pid, _ = api_create_product(client, h, name="虚构维修材料", track_inventory=True)
    first = models.BankAccount(account_id=aid, bank_name="虚构甲行", account_number="fixture-A",balance_l4=D("350"))
    second = models.BankAccount(account_id=aid,bank_name="虚构乙行",account_number="fixture-B",balance_l4=D("200"))
    db.add_all([first,second])
    db.commit()
    return h,sid,pid,first.id,second.id


def purchase(sid,pid,status="unpaid"):
    return dict(supplier_id=sid,purpose="materials",business_date="2026-09-16",payment_method="company",
                payment_status=status,idempotency_key="sample-first-material-purchase",
                items=[dict(product_id=pid,quantity=4,unit_price="33.25")])


def voucher(db,source,id_value):
    moves = db.query(AccountMove).filter_by(source_type=source,source_id=id_value,state="posted").all()
    move, = moves
    result = db.query(LedgerAccount.code,AccountMoveLine.debit_l2,AccountMoveLine.credit_l2).join(
        AccountMoveLine,AccountMoveLine.ledger_account_id==LedgerAccount.id).filter(
        AccountMoveLine.move_id==move.id)
    return sorted(map(tuple,result.all()))


@pytest.mark.parametrize("status",["partial","paid"])
def test_company_new_purchase_never_sets_unproved_paid_status(client,db,fresh_tables,tmp_path,status):
    h,sid,pid,_,_ = basics(client,db)
    blank = state(db)

    async def run():
        async with fresh(db,tmp_path) as call:
            request=purchase(sid,pid,status)
            preview=await call("create_no_invoice_purchase",dict(request,dry_run=True))
            assert state(db)==blank
            applied=await call("create_no_invoice_purchase",request)
            if applied.get("ok"):
                row=db.query(models.PurchaseOrder).one()
                assert row.payment_status==status and row.total_price_l1==D("133.00")
                assert voucher(db,"purchase_order",row.id)==[("1403",D("133"),D(0)),("2202",D(0),D("133"))]
                assert state(db)[4:9]==blank[4:9]
                print("WAVE3 baseline mismatch",status,"preview",preview.get("ok"),"formal",applied.get("ok"),
                      "stored",row.payment_status,"open GL payable 133.00, payments 0, bank flows 0",flush=True)
            assert not preview.get("ok") and not applied.get("ok")
            for reply in (preview,applied):
                assert reply["error"]["code"]=="VALIDATION_ERROR"
                assert "本次未登记" in reply["error"]["message"]
                assert "create_payment" in reply["error"]["ai_instruction"]
                assert "不重复" in reply["error"]["ai_instruction"]
            assert state(db)==blank
            http=client.post("/api/purchases/no-invoice",json=request,headers=h)
            assert http.status_code==422 and "本次未登记" in http.text,http.text
            assert state(db)==blank
    asyncio.run(run())


def test_company_new_purchase_and_actual_bank_payment_keep_separate_facts(client,db,fresh_tables,tmp_path):
    _,sid,pid,first,second=basics(client,db)
    aid=get_account_id()
    empty=state(db)
    order_args=purchase(sid,pid)

    async def run():
        async with fresh(db,tmp_path) as call:
            preview=await call("create_no_invoice_purchase",dict(order_args,dry_run=True))
            assert preview["ok"] and preview["dry_run"] and state(db)==empty
            successful=await call("create_no_invoice_purchase",order_args)
            assert successful["ok"]
            oid=successful["result"]["data"]["purchase_id"]
            assert voucher(db,"purchase_order",oid)==[("1403",D("133"),D(0)),("2202",D(0),D("133"))]
            stock=db.query(models.Inventory).one()
            assert (stock.account_id,stock.product_id,stock.quantity_l4,stock.total_value_l4)==(aid,pid,4,D("133"))
            assert state(db)[4:9]==empty[4:9]
            assert (await call("get_purchase_order",{"order_id":oid}))["order"]["payment_status"]=="unpaid"
            purchase_done=state(db)
            payment=dict(payment_type="purchase",related_entity_type="purchase_order",related_entity_id=oid,
                         bank_account_id=second,payment_method="company",payment_date="2026-09-18",
                         amount="44.25",withholding_tax_amount="0",idempotency_key="sample-real-bank-payment",
                         description="虚构已核同一采购单的乙行转款")
            peek=await call("create_payment",dict(payment,dry_run=True))
            assert peek["ok"] and peek["bank_account_id"]==second and state(db)==purchase_done,peek
            paid=await call("create_payment",payment)
            assert paid["ok"],paid
            pid_paid=paid["result"]["entity_id"]
            assert voucher(db,"payment",pid_paid)==[("1002",D(0),D("44.25")),("2202",D("44.25"),D(0))]
            assert db.get(models.BankAccount,first).balance_l4==350
            assert db.get(models.BankAccount,second).balance_l4==D("155.75")
            out=db.query(models.BankTransaction).one()
            assert (out.account_id,out.bank_account_id,out.source_id,out.amount_l1,out.transaction_type)==(
                aid,second,pid_paid,D("44.25"),"outflow")
            match=db.query(AccountPartialReconcile).one()
            assert match.amount_l2==D("44.25")
            sheet=(await call("get_balance_sheet",{"date":"2026-09-18"}))["balance_sheet"]
            assert D(str(sheet["accounts_payable"]["value"]))==D("88.75")
            assert db.query(models.Payment).count()==1 and db.query(models.PurchaseOrder).count()==1
            assert db.query(AccountMove).count()==2 and db.query(models.CashFlowTransaction).count()==0
            frozen=state(db)
        async with fresh(db,tmp_path) as call:
            old=await call("create_no_invoice_purchase",dict(order_args,dry_run=True))
            assert old["status"]=="already_recorded" and old["original_purchase"]["purchase_id"]==oid
            assert old["original_purchase"]["payment_status"]=="partial"
            same=(await call("create_no_invoice_purchase",order_args))["result"]["data"]
            assert same["idempotent_replay"] and same["purchase_id"]==oid and same["payment_status"]=="partial"
            retry=await call("create_payment",payment)
            assert retry["result"]["entity_id"]==pid_paid and retry["result"]["_idempotent"]
            assert state(db)==frozen
            print("B6 distinct non-cash facts: stock 4 at133, paid once44.25, bank155.75, balance88.75; exact reconnect retries do not write another business record.")
    asyncio.run(run())
