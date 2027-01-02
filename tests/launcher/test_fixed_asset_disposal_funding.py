"""Actual synthetic-engine disposal funding and period gate regression."""
import logging
import hashlib
import json
import os
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

from test_support.runtime import run_owned_synthetic_child


logger = logging.getLogger(__name__)

def test_fixed_asset_disposal_funding_and_period_gate():
    proc = run_owned_synthetic_child(__file__)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # These are emitted only after actual HTTP/stdio checks complete.
    assert "DISPOSAL_EXACT_REPLAY_AND_MISMATCH" in proc.stderr
    assert "ACTUAL_STDIO_DISPOSAL_APPROVED" in proc.stderr
    assert "CLOSED_REJECT_NO_WRITES" in proc.stderr


def _synthetic_child():
    import workspace,database,models
    from finance_integration import get_or_create_ledger_id
    from models_finance import AccountMove,AccountMoveLine,LedgerAccount
    from test_support.auth import ensure_test_user,issue_test_token
    from test_support.http_client import IsolatedTestClient
    from factories import ensure_identity_baseline
    from main import app
    assert os.environ["INVENTORY_TEST_MODE"]=="1"
    root=Path(os.environ["INVENTORY_WORKSPACE"]).resolve();path=Path(workspace.get_db_path()).resolve();assert path.parent==root
    workspace.ensure_workspace();database.init_db()
    database.set_maintenance_mode(True)
    try:
        with database.SessionLocal() as db:
            for aid,code in ((11,"SYNTH-A"),(22,"SYNTH-B")):
                acc=models.Account(id=aid,name="合成资产验收",code=code,type="company",taxpayer_type_l3="small_scale",urban_tax_rate_tier_l3="city",employee_count_l3=3,total_assets_l3=1000000)
                db.add(acc);db.flush();get_or_create_ledger_id(db,aid);ensure_identity_baseline(db,acc)
            db.commit()
    finally:database.set_maintenance_mode(False)
    with database.SessionLocal() as db:
        user=ensure_test_user(db,account_id=11,username="synthetic-asset-admin",password="SYNTH-only-test000",role="admin")
        token=issue_test_token(db,user)
        uid=db.get(models.Account,11).ledger_uid
    def snap():
        with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
            db.execute("PRAGMA query_only=ON")
            return {n:hashlib.sha256(repr(sorted(repr(x) for x in db.execute('SELECT * FROM "'+n+'"').fetchall())).encode()).hexdigest() for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    with IsolatedTestClient(app,token_provider=lambda:{"Authorization":"Bearer "+token}) as c:
        def req(method,route,aid=11,expected=200,**kw):
            r=c.request(method,"/api"+route,headers={"X-Account-ID":str(aid),"X-Operator":"user"},**kw)
            logger.info('%s %s %s %s', method, route, aid, r.status_code)
            if expected is not None:assert r.status_code==expected,r.text
            return r
        bank=req("POST","/bank-accounts",json={"bank_name":"合成到账A","account_number":"SYNTH-A","balance":0}).json()["id"]
        b2=req("POST","/bank-accounts",aid=22,json={"bank_name":"合成到账B","account_number":"SYNTH-B","balance":0}).json()["id"]
        def asset(tag, aid=11):
            return req("POST","/fixed-assets",aid=aid,json={"depreciation_method":"年限平均法","accumulated_depreciation":0,"status":"在用","asset_code":"FA-"+tag,"name":"合成"+tag,"category":"电子设备","original_value":"600","salvage_rate":"0.05","useful_life":36,"start_date":"2026-04-30","tax_rate":"0","payment_method":"company"}).json()["id"]
        def dispose(id,price,day="2026-06-10",bank_id=None,expected=200):
            p={"disposal_price":price,"disposal_date":day}
            if bank_id is not None:p["bank_account_id"]=bank_id
            return req("POST",f"/fixed-assets/{id}/dispose",params=p,expected=expected)
        def inspect(id):
            with database.SessionLocal() as db:
                a=db.get(models.FixedAsset,id)
                gl=Decimal("0")
                moves=db.query(AccountMove).filter_by(source_type="fixed_asset_disposal",source_id=id,is_reversal=False).all()
                for m in moves:
                    for line,code in db.query(AccountMoveLine,LedgerAccount.code).join(LedgerAccount,LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(AccountMoveLine.move_id==m.id).all():
                        if code=="1002":gl+=line.debit_l2-line.credit_l2
                txs=db.query(models.BankTransaction).filter_by(account_id=11,source_type="fixed_asset_disposal",source_id=id,is_reversed=False).all()
                actual=(a.status,gl,sum((t.amount_l1 for t in txs),Decimal("0")),len(txs))
                return actual
        def verify_receipt(value, asset_id, replayed, amount):
            assert value["asset_id"]==asset_id and value["replayed"] is replayed
            with database.SessionLocal() as db:
                move=db.get(AccountMove,value["voucher_id"])
                assert move.source_id==asset_id and move.source_type=="fixed_asset_disposal" and not move.is_reversal
                if Decimal(amount)==0:
                    assert value["bank_transaction_id"] is None
                else:
                    tx=db.get(models.BankTransaction,value["bank_transaction_id"])
                    assert tx.account_id==11 and tx.source_id==asset_id and tx.source_type=="fixed_asset_disposal"
                    assert tx.bank_account_id==bank and tx.amount_l1==Decimal(amount)
        pos=asset("positive");first=dispose(pos,100,bank_id=bank).json()
        verify_receipt(first,pos,False,100)
        assert inspect(pos)==("报废",Decimal(100),Decimal(100),1)
        prior=snap();replay=dispose(pos,100,bank_id=bank).json();assert snap()==prior
        verify_receipt(replay,pos,True,100)
        assert (first["voucher_id"],first["bank_transaction_id"])==(replay["voucher_id"],replay["bank_transaction_id"])
        changed=dispose(pos,101,bank_id=bank,expected=None);assert changed.status_code>=400 and snap()==prior
        logger.info('%s', "DISPOSAL_EXACT_REPLAY_AND_MISMATCH")
        zero=asset("zero");zr=dispose(zero,0).json();verify_receipt(zr,zero,False,0)
        assert inspect(zero)==("报废",Decimal(0),Decimal(0),0)
        for label,price,day,account in (("missing_bank",100,"2026-06-10",None),("early",100,"2026-04-01",bank),("negative",-1,"2026-06-10",None),("foreign_bank",100,"2026-06-10",b2)):
            target=asset(label);prior=snap();r=dispose(target,price,day,account,expected=None)
            assert r.status_code>=400 and snap()==prior and inspect(target)==("在用",Decimal(0),Decimal(0),0),(label,r.text)
            logger.info('%s %s %s %s', "REJECT_NO_WRITES", label, r.status_code, r.json()["error"]["code"])
        # MCP uses the same actual facts and approval route; no synthetic approval bypass.
        import asyncio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        mcpasset=asset("mcp")
        async def mcp_dispose():
            env=dict(os.environ)
            env["INVENTORY_MCP_ACCESS_TOKEN"]=token
            params=StdioServerParameters(command=sys.executable,args=["-B","-m","mcp_server.server"],
                                         cwd=str(Path.cwd()),env=env)
            async with stdio_client(params) as (reader,writer):
                async with ClientSession(reader,writer) as session:
                    await session.initialize()
                    async def call(name, **kw):
                        res=await session.call_tool(name,kw)
                        return res.isError,json.loads(res.content[0].text)
                    err,info=await call("get_connection_context")
                    assert not err
                    err,select=await call("set_current_account",account_id=11,ledger_uid=uid,
                                          instance_id=info["identity"]["instance_id"])
                    assert not err,select
                    prior=snap()
                    err,missing=await call("dispose_fixed_asset",asset_id=mcpasset,
                                           disposal_price=29,disposal_date="2026-06-12",dry_run=True)
                    assert err and snap()==prior,missing
                    intent={"asset_id":mcpasset,"disposal_price":29,"disposal_date":"2026-06-12","bank_account_id":bank}
                    err,preview=await call("dispose_fixed_asset",**intent,dry_run=True)
                    assert not err and preview.get("dry_run") and snap()==prior,preview
                    err,pending=await call("dispose_fixed_asset",**intent)
                    assert not err and pending.get("status")=="pending_confirmation",pending
                    # Approval metadata is allowed; verify business facts still absent before the actual confirmed retry.
                    assert inspect(mcpasset)==("在用",Decimal(0),Decimal(0),0)
                    approved=req("POST","/confirm/"+pending["confirm_token"]).json()
                    assert approved.get("status")=="approved" and inspect(mcpasset)==("在用",Decimal(0),Decimal(0),0)
                    err,done=await call("dispose_fixed_asset",**intent,confirm_token=pending["confirm_token"])
                    assert not err and done.get("ok"),done
                    verify_receipt(done["result"],mcpasset,False,29)
                    assert inspect(mcpasset)==("报废",Decimal(29),Decimal(29),1)
                    logger.info('%s', "ACTUAL_STDIO_DISPOSAL_APPROVED")
        asyncio.run(mcp_dispose())
        closeasset=asset("closed")
        other_asset=asset("foreign-closed-control", aid=22)
        closed=req("POST","/finance/month-close",json={"period":"2026-06","require_confirm":True},expected=None)
        logger.info('%s %s %s', "CLOSE", closed.status_code, closed.json().get("error"))
        assert closed.status_code==200,closed.text
        assert closed.json()["status"]=="ok" and closed.json()["closed_state"]["closed"] is True,closed.text
        # The exact old 6/10 request comes before the now genuinely posted
        # 6/30 monthly depreciation, not from corrupt or hypothetical history.
        with database.SessionLocal() as db:
            row=db.query(models.FixedAssetDepreciation).filter_by(account_id=11,asset_id=closeasset,period="2026-06").one()
            move=db.query(AccountMove).filter_by(source_type="fixed_asset_depreciation",source_id=row.id,
                                                state="posted",is_reversal=False).one()
            from datetime import date
            assert row.amount_l2>0 and move.date_l1==date(2026,6,30)
        prior=snap()
        foreign=dispose(other_asset,0,expected=404)
        assert foreign.json()["error"]["code"]=="FIXED_ASSET_NOT_FOUND", foreign.text
        assert snap()==prior
        r=dispose(closeasset,0,expected=409)
        assert r.json()["error"]["code"]=="PERIOD_CLOSED", r.text
        after=snap()
        assert after==prior, sorted(k for k in prior.keys() | after.keys() if prior.get(k)!=after.get(k))
        assert inspect(closeasset)==("在用",Decimal(0),Decimal(0),0)
        logger.info('%s', "CLOSED_REJECT_NO_WRITES")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if sys.argv[1:] == ["--synthetic-child"]:
        _synthetic_child()
    else:
        test_fixed_asset_disposal_funding_and_period_gate()
