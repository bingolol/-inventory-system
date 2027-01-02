"""Independent real-engine/read-only/stdio and attachment rollback regression.

The child owns a fresh synthetic workspace; no production credentials or data.
"""
import logging
import os
import sys
from pathlib import Path

from test_support.runtime import run_owned_synthetic_child


logger = logging.getLogger(__name__)

def test_project_read_scope_and_personal_attachment_rollback():
    proc = run_owned_synthetic_child(__file__)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "READY_NO_GL" in proc.stderr and "REAL_STDIO_PARITY" in proc.stderr
    assert "HISTORICAL_FOREIGN_VOUCHER_REJECT" in proc.stderr
    assert "AFTER_FLUSH_ROLLBACK_KEEP_FILE" in proc.stderr
    assert "SUCCESS_SOFT_DELETE_RETAINS_AUDIT_ORIGINAL" in proc.stderr


def _synthetic_child():
    assert os.environ["INVENTORY_TEST_MODE"]=="1"
    import workspace
    assert workspace.get_test_run_id()==os.environ["INVENTORY_TEST_RUN_ID"]
    root=Path(os.environ["INVENTORY_WORKSPACE"]).resolve()
    path=Path(workspace.get_db_path()).resolve()
    assert path.parent==root and not path.exists()
    workspace.ensure_workspace()
    import database,models
    from finance_integration import get_or_create_ledger_id
    database.init_db()
    database.set_maintenance_mode(True)
    try:
        with database.SessionLocal() as db:
            for aid,code,init_gl in ((11,"SYNTH-A",True),(22,"SYNTH-B",True),(33,"SYNTH-NO-GL",False)):
                obj=models.Account(id=aid,name="合成主验",code=code,type="company",taxpayer_type_l3="small_scale",urban_tax_rate_tier_l3="city")
                db.add(obj);db.flush()
                if init_gl:get_or_create_ledger_id(db,aid)
            db.commit()
    finally: database.set_maintenance_mode(False)
    from test_support.auth import ensure_test_user,issue_test_token
    with database.SessionLocal() as db:
        user=ensure_test_user(db,account_id=11,username="synthetic-batch4-admin",password="SYNTHETIC-only-test000",role="admin")
        access=issue_test_token(db,user)
        uids={aid:db.get(models.Account,aid).ledger_uid for aid in (11,22,33)}
    from main import app
    from test_support.http_client import IsolatedTestClient
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from commands.personal_commands import DeletePersonalTransactionHandler
    from errors import BusinessError,ErrorCode
    import sqlite3,hashlib,base64,json,asyncio
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client

    PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1S8AAAAASUVORK5CYII=')
    def sha(b):return hashlib.sha256(b).hexdigest()
    def snapshot():
        with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
            db.execute("PRAGMA query_only=ON")
            return {n:sha(repr(sorted(repr(row) for row in db.execute('SELECT * FROM "'+n+'"').fetchall())).encode()) for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    def fpath(url):
        v=Path(workspace.get_uploads_root())/url.removeprefix("/uploads/")
        assert v.resolve().is_relative_to(root)
        return v

    with IsolatedTestClient(app,token_provider=lambda:{"Authorization":"Bearer "+access}) as client:
        def req(method,route,aid=11,status=200,**kw):
            r=client.request(method,"/api"+route,headers={"X-Account-ID":str(aid),"X-Operator":"user"},**kw)
            logger.info('%s %s %s %s', method, route, aid, r.status_code)
            if status is not None:assert r.status_code==status,r.text
            return r

        flush=[]
        def watch(db,*args):
            if db.new or db.dirty or db.deleted:flush.append([type(x).__name__ for x in db.new|db.dirty|db.deleted])
        event.listen(Session,"before_flush",watch)
        try:
            prior=snapshot()
            empty=req("GET","/projects/collectable-advances",aid=33).json()
            assert empty["ledger_state"]=="not_initialized" and empty["items"]==[] and "待核实" in empty["note"]
            assert not flush and snapshot()==prior
        finally:event.remove(Session,"before_flush",watch)
        logger.info('%s %s %s %s %s %s', "READY_NO_GL", empty, "DML_FLUSH", len(flush), "FULL_DB_DELTA", [])
        a=req("POST","/personal-advances",json={"advancer_name":"合成A","amount":"123.45","advance_date":"2026-04-10","debit_account_code":"4001","description":"A合成原单"}).json()["entity_id"]
        b=req("POST","/personal-advances",aid=22,json={"advancer_name":"合成B","amount":"87.65","advance_date":"2026-04-10","debit_account_code":"4001","description":"B合成原单"}).json()["entity_id"]
        prior=snapshot()
        ready=req("GET","/projects/collectable-advances").json()
        assert ready["ledger_state"]=="ready" and len(ready["items"])==1
        assert ready["items"][0]["id"]==a and ready["items"][0]["amount"]==123.45 and ready["items"][0]["collectable"] is True
        assert snapshot()==prior
        async def stdio():
            env=dict(os.environ);env["INVENTORY_MCP_ACCESS_TOKEN"]=access
            params=StdioServerParameters(command=sys.executable,args=["-B","-m","mcp_server.server"],cwd=str(Path.cwd()),env=env)
            async with stdio_client(params) as (reader,writer):
                async with ClientSession(reader,writer) as session:
                    await session.initialize()
                    async def call(tool,**kw):
                        r=await session.call_tool(tool,kw)
                        out=json.loads(r.content[0].text)
                        assert not r.isError and isinstance(out,dict) and "error" not in out,(tool,out)
                        return out
                    info=await call("get_connection_context")
                    for aid,expected in ((11,ready),(33,empty)):
                        await call("set_current_account",account_id=aid,ledger_uid=uids[aid],instance_id=info["identity"]["instance_id"])
                        prior=snapshot()
                        answer=await call("list_collectable_advances")
                        assert answer["ok"] and answer["result"]==expected,(answer,expected)
                        assert snapshot()==prior
                        logger.info('%s %s %s %s %s', "REAL_STDIO_PARITY", aid, answer["result"]["ledger_state"], "FULL_DB_DELTA", [])
        asyncio.run(stdio())
        def project_cost(aid,amount,day):
            pr=req("POST","/projects",aid=aid,json={"name":"合成归集"+str(aid),"status":"active"}).json()["data"]["id"]
            entry=req("POST","/projects/cost-entries",aid=aid,json={"project_id":pr,"entry_type":"outsource_services","amount":amount,"entry_date":day,"channel":"payable","withholding_tax_amount":"0"}).json()["entity_id"]
            return pr,entry
        pa,ea=project_cost(11,"11","2026-04-10")
        pb,eb=project_cost(22,"23","2026-05-19")
        correct=req("GET",f"/projects/{pa}/cost-entries").json()["items"][0]
        assert correct["amount"]==11 and correct["voucher_date"]=="2026-04-10"
        # Intentionally synthesize the one historical wrong reference in the owned fixture database.
        # No triggers are disabled or changed; the following actual HTTP request uses normal authority.
        database.set_maintenance_mode(True)
        try:
            with database.SessionLocal() as db:
                arow=db.get(models.ProjectCostEntry,ea);brow=db.get(models.ProjectCostEntry,eb)
                assert arow.account_id==11 and brow.account_id==22 and arow.voucher_ref!=brow.voucher_ref
                arow.voucher_ref=brow.voucher_ref
                db.commit()
        finally:database.set_maintenance_mode(False)
        prior=snapshot()
        invalid=req("GET",f"/projects/{pa}/cost-entries",status=None)
        assert invalid.status_code>=400 and invalid.json()["error"]["code"]=="LEDGER_OWNERSHIP_UNRESOLVED"
        assert snapshot()==prior and "2026-05-19" not in invalid.text
        logger.info('%s %s %s %s', "HISTORICAL_FOREIGN_VOUCHER_REJECT", invalid.status_code, "FULL_DB_DELTA", [])
        # Real owner-generated attachment from this test; no direct references outside this owned workspace.
        orig=req("POST","/personal",json={"type":"expense","amount":"88","category":"餐饮","date":"2026-04-10","description":"合成原流水"}).json()
        attachment=req("POST","/upload/image",data={"business_type":"personal","record_id":orig["id"]},files={"file":("synthetic.png",PNG,"image/png")}).json()
        image=attachment["image_url"]
        assert sha(client.get(image,headers={"X-Account-ID":"11"}).content)==sha(PNG)
        from models_attachments import BusinessImageAttachment
        with database.SessionLocal() as db:
            row=db.get(BusinessImageAttachment,attachment["id"])
            file=(Path(workspace.get_uploads_dir())/row.ledger_uid/row.stored_name).resolve()
            assert file.is_relative_to(root) and file.exists()
        # This exact T1 revision still accepts the legacy image_url pointer on personal correction.
        # Legal own-origin attachment metadata stays tied to original record for audit.
        corrected=req("PUT",f"/personal/{orig['id']}",json={"amount":"99","image_url":image}).json()
        assert corrected["image_url"]==image and corrected["id"]!=orig["id"]
        digest=sha(file.read_bytes())
        prior=snapshot()
        req("DELETE",f"/personal/{orig['id']}",status=404)
        assert snapshot()==prior and sha(file.read_bytes())==digest
        logger.info('%s %s', "STALE_ID_KEEP_FILE", digest)
        original=DeletePersonalTransactionHandler.handle
        def fail_after_flush(self,cmd,db):
            assert original(self,cmd,db)
            raise BusinessError(code=ErrorCode.INTERNAL_ERROR,message="synthetic fault after real flush")
        DeletePersonalTransactionHandler.handle=fail_after_flush
        try:
            prior=snapshot()
            req("DELETE",f"/personal/{corrected['id']}",status=500)
            assert snapshot()==prior and sha(file.read_bytes())==digest
        finally:DeletePersonalTransactionHandler.handle=original
        logger.info('%s %s', "AFTER_FLUSH_ROLLBACK_KEEP_FILE", digest)
        req("DELETE",f"/personal/{corrected['id']}")
        with database.SessionLocal() as db:
            assert db.get(models.PersonalTransaction,corrected["id"]).is_reversed
        assert sha(file.read_bytes())==digest
        logger.info('%s %s', "SUCCESS_SOFT_DELETE_RETAINS_AUDIT_ORIGINAL", digest)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if sys.argv[1:] == ["--synthetic-child"]:
        _synthetic_child()
    else:
        test_project_read_scope_and_personal_attachment_rollback()
