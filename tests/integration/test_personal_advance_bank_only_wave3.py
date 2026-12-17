"""新偿还必须走认准的银行；禁止用旧版/无护栏运行此组。"""
import asyncio
from decimal import Decimal as D

import models
from factories import ensure_default_account
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, LedgerAccountBalance
from tests.integration.audit_transport_context import fresh


def _same(db):
    db.expire_all()
    tabs = (models.PersonalAdvance, models.PersonalAdvanceRepayment, models.PersonalAdvanceRepaymentAllocation,
            models.BankAccount, models.BankTransaction, models.Payment, models.Receipt, models.CashFlowTransaction,
            AccountMove, AccountMoveLine, LedgerAccountBalance)
    return tuple(tuple(tuple(x) for x in db.execute(t.__table__.select().order_by(t.id))) for t in tabs)


def _seed_banks(db, aid):
    outside = aid + 19
    ensure_default_account(db, account_id=outside, name="虚构另一账本", code="fictional-test-other-bank")
    ids = []
    for account, label, balance in ((aid,"甲银行",D("330")), (aid,"乙银行",D("240.50")),
                                    (outside,"虚构外账",D("777"))):
        row = models.BankAccount(account_id=account, bank_name=label, account_number="fixture-"+label,
                                 balance_l4=balance)
        db.add(row)
        db.flush()
        ids.append(row.id)
    db.commit()
    return ids


_ADVANCE = dict(advancer_name="虚构员工", amount=101.25, advance_date="2026-10-15",
                debit_account_code="6601", description="虚构员工已代付办公材料")
_BASE = dict(amount="40.25", repayment_date="2026-10-17", description="虚构公司乙行归还")


def test_selected_second_bank_repayment_and_keyed_replay(client, db, fresh_tables, tmp_path):
    aid = get_account_id()
    first, second, foreign = _seed_banks(db, aid)
    h = make_headers(account_id=aid)

    async def run_flow():
        async with fresh(db, tmp_path) as call:
            before = _same(db)
            created = await call("create_personal_advance", _ADVANCE)
            assert created["ok"]
            advance_id = created["result"]["data"]["id"]
            assert advanced_journal(db) == [("2241", D(0), D("101.25")), ("6601", D("101.25"), D(0))]
            frozen = _same(db)
            assert frozen[3:8] == before[3:8]
            core = dict(_BASE, advance_id=advance_id, request_id="fixture-bank-pay-back-1")
            url = f"/api/personal-advances/{advance_id}/repay"
            # Only candidate negatives: shared guard should reject every case before any write.
            for extra, code in (({}, "VALIDATION_ERROR"), ({"bank_account_id":None}, "VALIDATION_ERROR"),
                                ({"bank_account_id":0}, "VALIDATION_ERROR"), ({"bank_account_id":True}, "VALIDATION_ERROR"),
                                ({"bank_account_id":str(second)}, "VALIDATION_ERROR"),
                                ({"bank_account_id":foreign}, "BANK_ACCOUNT_NOT_FOUND")):
                for dry in (True,False):
                    result = await call("repay_personal_advance", dict(core, dry_run=dry, **extra))
                    assert not result["ok"] and result["error"]["code"] == code, result
                    if "bank_account_id" not in extra or extra.get("bank_account_id")==None:
                        assert "未记账" in result["error"]["message"] and "现金未开放" in result["error"]["message"]
                    assert _same(db) == frozen
                sent = {k:v for k,v in dict(core, **extra).items() if k != "advance_id"}
                http = client.post(url, json=sent, headers=h)
                assert http.status_code == (404 if code == "BANK_ACCOUNT_NOT_FOUND" else 422), http.text
                assert _same(db) == frozen
            args = dict(core, bank_account_id=second)
            preview = await call("repay_personal_advance", dict(args, dry_run=True))
            assert preview["dry_run"] and preview["bank_account_id"] == second
            assert preview["bank_account_name"] == "乙银行"
            assert D(str(preview["amount_with_tax"])) == D("40.25")
            assert "贷:1002" in preview["accounting_hint"] and "1001" not in preview["accounting_hint"]
            assert _same(db) == frozen

            posted = await call("repay_personal_advance", args)
            assert posted["ok"], posted
            result = posted["result"]
            rid = result["entity_id"]
            aid_out = result["data"]["advance"]
            assert D(str(aid_out["remaining_amount"])) == D("61.00")
            assert D(str(aid_out["paid_amount"])) == D("40.25")
            out = result["data"]["repayment"]
            assert out["bank_account_id"] == second and out["advance_id"] == advance_id
            tx = db.get(models.BankTransaction,out["bank_transaction_id"])
            assert (tx.account_id,tx.bank_account_id,tx.source_id,tx.transaction_type,tx.amount_l1)==(
                aid,second,rid,"outflow",D("40.25"))
            alloc = db.query(models.PersonalAdvanceRepaymentAllocation).one()
            assert (alloc.account_id,alloc.advance_id,alloc.repayment_id,alloc.amount_l1)==(
                aid,advance_id,rid,D("40.25"))
            assert advanced_journal(db, rid)==[("1002",D(0),D("40.25")),("2241",D("40.25"),D(0))]
            assert db.query(AccountMove).count()==2 and db.query(models.BankTransaction).count()==1
            assert db.query(models.Payment).count()==0 and db.query(models.CashFlowTransaction).count()==0
            assert funds(db, first, second, foreign)==[D("330"),D("200.25"),D("777")]
            settled = _same(db)
        async with fresh(db, tmp_path) as call:
            peek = await call("repay_personal_advance", dict(args, dry_run=True))
            assert peek["status"]=="already_recorded" and peek["repayment_id"]==rid
            assert "无需再次确认" in peek["message"] and _same(db)==settled
            retry = await call("repay_personal_advance", dict(args, amount=40.25))
            assert retry["result"]["entity_id"]==rid and retry["result"]["changes"]["replayed"]
            sent = {k:v for k,v in args.items() if k!="advance_id"}
            http = client.post(url,json=sent,headers=h)
            assert http.status_code==200 and http.json()["entity_id"]==rid
            assert http.json()["changes"]["replayed"]
            history = client.get(f"/api/personal-advances/{advance_id}/repayments",headers=h)
            assert history.status_code==200 and [x["id"] for x in history.json()]==[rid]
            for change in ({"amount":"40.24"},{"bank_account_id":first}):
                for dry in (True,False):
                    changed = await call("repay_personal_advance",dict(args,dry_run=dry,**change))
                    assert changed["error"]["code"]=="DUPLICATE_ENTRY", changed
                    assert changed["error"]["data"]["repayment_id"]==rid
            assert _same(db)==settled
            print("Wave3 B: absent/invalid/foreign bank blocked; actual 2241->1002, second bank only 240.50->200.25, outstanding61; keyed reconnect and HTTP original receipts, no duplicate.")
            # A distinct, explicitly verified second transfer can be same day/same amount.
            another = await call("repay_personal_advance",dict(args,request_id="fixture-bank-pay-back-2"))
            assert another["ok"] and another["result"]["entity_id"]!=rid
            assert D(str(another["result"]["data"]["advance"]["remaining_amount"]))==D("20.75")
            assert funds(db,first,second,foreign)==[D("330"),D("160"),D("777")]
            assert db.query(models.PersonalAdvanceRepayment).count()==db.query(models.BankTransaction).count()==2
            assert db.query(models.Payment).count()==0 and db.query(models.CashFlowTransaction).count()==0
    asyncio.run(run_flow())


def funds(db,*ids):
    db.expire_all()
    return [db.get(models.BankAccount,k).balance_l4 for k in ids]


def advanced_journal(db, rid=None):
    db.expire_all()
    query = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id==LedgerAccount.id).join(
        AccountMove, AccountMove.id==AccountMoveLine.move_id)
    if rid is not None:
        query=query.filter(AccountMove.source_id==rid,AccountMove.source_type=="personal_advance_repay",
                           AccountMove.state=="posted")
    return sorted(map(tuple,query.all()))


def test_existing_web_bank_payment_without_new_field(client, db, fresh_tables):
    """明确银行的普通网页用法仍可一次登记；无号不假定可自动重试。"""
    aid = get_account_id()
    a,b,c = _seed_banks(db,aid)
    h = make_headers(account_id=aid)
    initial = client.post("/api/personal-advances",json=_ADVANCE,headers=h)
    assert initial.status_code==200, initial.text
    ad = initial.json()["entity_id"]
    sent = client.post(f"/api/personal-advances/{ad}/repay",json=dict(_BASE,bank_account_id=b),headers=h)
    assert sent.status_code==200,sent.text
    out = sent.json()
    assert out["data"]["repayment"]["bank_account_id"]==b
    assert D(str(out["data"]["advance"]["remaining_amount"]))==D("61.00")
    assert advanced_journal(db,out["entity_id"])==[("1002",D(0),D("40.25")),("2241",D("40.25"),D(0))]
    assert funds(db,a,b,c)==[D("330"),D("200.25"),D("777")]
    assert db.query(models.Payment).count()==0 and db.query(models.BankTransaction).count()==1
