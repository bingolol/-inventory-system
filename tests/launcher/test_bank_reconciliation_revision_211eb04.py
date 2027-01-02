"""Report 05/06: actual authenticated HTTP and real isolated SQLite, no ORM seam mocks."""
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import os
import secrets
import sqlite3
import threading
import sys
import uuid
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT / "scripts"))
from run_isolated_browser_tests import (
    OwnedTestWorkspace, reserve_port, build_identity, start_child, wait_for_identity,
)


@contextmanager
def isolated():
    with OwnedTestWorkspace() as work:
        port=reserve_port();url=f"http://127.0.0.1:{port}"
        env=work.environment();identity=build_identity(ROOT,work.root)
        log=work.root/"service.log"
        child=start_child([sys.executable,"-m","uvicorn","main:app","--host","127.0.0.1","--port",str(port),"--timeout-keep-alive",str(75)],ROOT/"backend",env,log)
        try:
            wait_for_identity(child,url,dict(identity=identity,run_id=work.run_id),log)
            with httpx.Client(base_url=url+"/api/",headers={"X-Instance-ID":identity["instance_id"],"X-Operator":"user"},trust_env=False,timeout=40) as c:
                user="test"+uuid.uuid4().hex[:8];password="T6-"+secrets.token_urlsafe(22)
                r=c.post("auth/register",json={"username":user,
                    "password":password,"taxpayer_type":"small_scale","urban_tax_rate_tier":"city"})
                assert r.status_code==200,r.text
                c.headers.update({"Authorization":"Bearer "+r.json()["access_token"]})
                c.synthetic_login=(user,password)
                c.synthetic_workspace=work.root
                yield c
        except Exception:
            if log.exists(): logger.error('%s', log.read_text("utf-8",errors="replace")[-14000:])
            raise
        finally:
            if child.poll() is None:child.terminate()
            child.wait(timeout=10)


def ok(c,method,path,**kw):
    r=c.request(method,path,**kw);assert r.status_code==200,(path,r.status_code,r.text);return r.json()


def new(c,name):
    a=ok(c,"POST","accounts",json={"name":name,"code":"test"+uuid.uuid4().hex[:9],"type":"company",
        "taxpayer_type":"small_scale","urban_tax_rate_tier":"city","employee_count":1,"total_assets":0})
    a=next(x for x in ok(c,"GET","accounts") if x["id"]==a["id"])
    c.headers.update({"X-Account-ID":str(a["id"]),"X-Ledger-UID":a["ledger_uid"],
        "X-Ledger-Revision":str(a["lifecycle_revision"]),"X-Ledger-Grant":a["membership_generation"]})
    bank=ok(c,"POST","bank-accounts",json={"bank_name":"合成银行","account_number":"TEST"+uuid.uuid4().hex[:6],"balance":0})
    return bank.get("id") or bank["entity_id"]


def statement(c,b,opening,closing,amt,desc):
    return ok(c,"POST","bank/statement",json={"bank_account_id":b,"period_start":"2026-08-01","period_end":"2026-08-31",
        "opening_balance":str(opening),"closing_balance":str(closing),"basis_source_type":"system_query",
        "basis_source_detail":"合成完整银行原件","basis_confirmed":True,
        "lines":[{"transaction_date":"2026-08-05","amount":str(amt),"description":desc}]})["id"]


def entry(c,b,amt,day):
    return ok(c,"POST","bank/entry",json={"entry_type":"interest_income","amount":str(amt),
        "transaction_date":day,"bank_account_id":b})


def params(b,s):return {"period":"2026-08","bank_account_id":b,"statement_id":s}


def snapshot(c,b):
    banks=ok(c,"GET","bank-accounts")["items"]; bank=next(x for x in banks if x["id"]==b)
    tx=ok(c,"GET","bank-transactions",params={"bank_account_id":b})["items"]
    moves=ok(c,"GET","finance/journal/moves",params={"page_size":100})["items"]
    return (str(bank["balance"]),[x["id"] for x in tx],[(x["id"],x["move_type"],x["state"]) for x in moves])


def test_report_05_and_06():
    with isolated() as c:
        for desc in ("COFFEE SHOP","物业管理费","银行转账手续费","咖啡店"):
            b=new(c,"性质"+desc);entry(c,b,100,"2026-07-22")
            s=statement(c,b,100,80,-20,desc);rec=ok(c,"POST","bank/reconcile",params=params(b,s));rid=rec["id"]
            current=ok(c,"GET","bank/reconciliation",params=params(b,s));item=current["items"][0]
            assert item["action"] is None and item["fee_kind"] is None and not current["can_generate"]
            before=snapshot(c,b)
            for _ in range(2):
                result=ok(c,"POST",f"bank/reconciliation/{rid}/generate-entry")
                assert result=={"generated":0,"entries":[]} and snapshot(c,b)==before
            logger.info('%s %s %s', "NO_AUTO_FEE", desc, before)
            if desc!="银行转账手续费":continue
            path=f"bank/reconciliation/{rid}/items/{item['id']}/confirm-fee"
            body={"statement_line_id":item["statement_line_id"],"fee_kind":"bank_fee","basis":"合成银行回单明确显示银行自身转账手续费"}
            for patch in ({"fee_kind":"interest_income"},{"basis":" "},{"basis":"银行转账手续费"},{"statement_line_id":item["statement_line_id"]+10000}):
                r=c.post(path,json={**body,**patch});assert r.status_code in (403,404,409,422),r.text
                assert snapshot(c,b)==before
            confirmed=ok(c,"POST",path,json=body);assert not confirmed["idempotent_replay"] and snapshot(c,b)==before
            again=ok(c,"POST",path,json=body);assert again["idempotent_replay"]
            r=c.post(path,json={**body,"basis":"变更依据"});assert r.status_code in (409,422)
            current=ok(c,"GET","bank/reconciliation",params=params(b,s))
            assert current["can_generate"] and current["items"][0]["fee_kind"]=="bank_fee"
            out=ok(c,"POST",f"bank/reconciliation/{rid}/generate-entry")
            assert out["generated"]==1 and len(out["entries"])==1
            after=snapshot(c,b);assert float(after[0])==80 and len(after[1])==len(before[1])+1 and len(after[2])==len(before[2])+1
            replay=ok(c,"POST",f"bank/reconciliation/{rid}/generate-entry")
            assert replay["generated"]==0 and replay["entries"]==out["entries"] and snapshot(c,b)==after
            logger.info('%s %s %s', "EXPLICIT_FEE_EXACT_REPLAY", out, after)
        # True positive inflow must also be explicit; the same source is counted once.
        b=new(c,"人工确认结息");s=statement(c,b,0,7,7,"银行结息")
        rec=ok(c,"POST","bank/reconcile",params=params(b,s));rid=rec["id"]
        current=ok(c,"GET","bank/reconciliation",params=params(b,s));item,=current["items"]
        assert item["fee_suggestion"]=="interest_income" and not current["can_generate"]
        assert ok(c,"POST",f"bank/reconciliation/{rid}/generate-entry")["generated"]==0
        ok(c,"POST",f"bank/reconciliation/{rid}/items/{item['id']}/confirm-fee",json={"statement_line_id":item["statement_line_id"],"fee_kind":"interest_income","basis":"合成完整银行原件对应结息记录"})
        out=ok(c,"POST",f"bank/reconciliation/{rid}/generate-entry")
        assert out["generated"]==1 and float(snapshot(c,b)[0])==7
        logger.info('%s %s', "EXPLICIT_INTEREST", out)

        # Existing old real match must survive alongside newly matched original.
        b=new(c,"利息补录更正");entry(c,b,10,"2026-08-02")
        s=ok(c,"POST","bank/statement",json={"bank_account_id":b,"period_start":"2026-08-01","period_end":"2026-08-31",
            "opening_balance":"0","closing_balance":"30","basis_source_type":"system_query","basis_source_detail":"两条合成完整原件","basis_confirmed":True,
            "lines":[{"transaction_date":"2026-08-02","amount":"10","description":"原已登记利息"},{"transaction_date":"2026-08-05","amount":"20","description":"活期季度息"}]})["id"]
        first=ok(c,"POST","bank/reconcile",params=params(b,s));rid=first["id"]
        assert first["balanced"] and first["book_balance"]==10
        old=ok(c,"GET","bank/reconciliation",params=params(b,s));old_item=old["items"][0];line=old_item["statement_line_id"]
        old_matches=ok(c,"GET",f"bank/statement/{s}")["lines"]
        existing=next(x for x in old_matches if x["id"]!=line)
        assert len(existing["matched_tx_ids"])==1
        entry(c,b,20,"2026-08-05");before=snapshot(c,b)
        tx=next(x for x in before[1] if x not in existing["matched_tx_ids"])
        for path,body in [(f"bank/reconciliation/{rid}/confirm",None),
                          (f"bank/reconciliation/{rid}/match",{"stmt_line_ids":[line],"bank_tx_ids":[tx],"reason":"原真实利息"})]:
            r=c.post(path,json=body);assert r.status_code in (409,422),r.text
            assert snapshot(c,b)==before
        stale=ok(c,"GET","bank/reconciliation",params=params(b,s))
        assert stale["reason_code"]=="bank_book_source_changed" and stale["can_revise"]
        path=f"bank/reconciliation/{rid}/revise";body={"reason":"核实原件后已实际补录同笔利息"}
        r=c.post(path,json={"reason":" "});assert r.status_code in (409,422)
        second=ok(c,"POST",path,json=body);sid=second["id"]
        assert sid!=rid and second["supersedes_id"]==rid and second["book_balance"]==30 and second["balanced"]
        assert snapshot(c,b)==before
        replay=ok(c,"POST",path,json=body);assert replay["id"]==sid and replay["idempotent_replay"]
        r=c.post(path,json={"reason":"改变原次"});assert r.status_code in (409,422)
        latest=ok(c,"GET","bank/reconciliation",params=params(b,s));assert latest["id"]==sid and latest["items"]==[]
        historical=latest["history"][0];assert historical["id"]==rid and historical["items"][0]["id"]==old_item["id"]
        archived={x["line_id"]:x for x in historical["archived_matches"]}
        assert archived[line]=={"line_id":line,"matched_tx_ids":[],"match_group_id":None,"is_fee":False}
        assert archived[existing["id"]]["matched_tx_ids"]==existing["matched_tx_ids"]
        matches={x["id"]:x for x in ok(c,"GET",f"bank/statement/{s}")["lines"]}
        assert matches[line]["matched_tx_ids"]==[tx] and matches[existing["id"]]["matched_tx_ids"]==existing["matched_tx_ids"]
        for action in ("confirm","generate-entry"):
            r=c.post(f"bank/reconciliation/{rid}/{action}");assert r.status_code in (409,422)
        assert snapshot(c,b)==before
        assert ok(c,"POST",f"bank/reconciliation/{sid}/confirm")["status"]=="confirmed"
        assert ok(c,"GET","bank/reconciliation",params=params(b,s))["status"]=="confirmed"
        logger.info('%s %s %s %s', "REVISED_MATCHED_CONFIRMED", rid, sid, before)
        # Independent, explicit synthetic filing qualification; no bypass of tax gate.
        aid=c.headers["X-Account-ID"]
        for quarter in (1,2,3):
            ok(c,"POST",f"accounts/{aid}/qualification-facts",json={"caliber":"prepayment","year":2026,"quarter":quarter,
                "employee_count":1,"asset_input_value":"10000","asset_input_unit":"元","industry_restricted":False,
                "industry_source":"合成行业依据","small_micro_declared":True,"source_file":"仅合成季度表","source_location":"第3页","verify_status":"qualified"})
        preview=ok(c,"GET","finance/month-close/preview",params={"period":"2026-08"})
        assert not any("银行对账未完成" in str(x) for x in preview.get("blockers",[])),preview
        r=c.post("finance/month-close",json={"period":"2026-08","require_confirm":True})
        assert r.status_code==200,(r.status_code,r.text)
        logger.info('%s %s', "MONTH_END_CLOSE", r.status_code)
        closed_before=snapshot(c,b)
        r=c.post(f"bank/reconciliation/{sid}/revise",json={"reason":"已结期不得改历史调节表"})
        assert r.status_code==409 and snapshot(c,b)==closed_before,r.text


def test_report_06_revise_concurrent_requests():
    """Two simultaneous official HTTP requests cannot fork the same original revision."""
    same_reason_failures=[]
    with isolated() as c:
        for identical in (True, False):
            b=new(c,"合成并发同理由" if identical else "合成并发不同理由")
            sid=statement(c,b,0,20,20,"合成银行原件：实际结息")
            old=ok(c,"POST","bank/reconcile",params=params(b,sid));rid=old["id"]
            entry(c,b,20,"2026-08-05")
            stale=ok(c,"GET","bank/reconciliation",params=params(b,sid))
            assert stale["id"]==rid and stale["can_revise"]
            before=snapshot(c,b)
            reasons=("核对原件后补录同一笔实际结息",)*2 if identical else (
                "核对原件后补录同一笔实际结息", "另一人核对后说明实际结息")
            barrier=threading.Barrier(2)
            scope=dict(c.headers)
            endpoint=str(c.base_url)
            def request(reason):
                with httpx.Client(base_url=endpoint,headers=scope,trust_env=False,timeout=40) as worker:
                    barrier.wait(timeout=10)
                    return worker.post(f"bank/reconciliation/{rid}/revise",json={"reason":reason})
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses=list(pool.map(request,reasons))
            successes=[r.json() for r in responses if r.status_code==200]
            if identical:
                # Preserve the full idempotency assertion but establish both physical
                # chains before reporting any safe rejection as a usability failure.
                if (len(successes)!=2 or len({r["id"] for r in successes})!=1
                        or sorted(bool(r["idempotent_replay"]) for r in successes)!=[False,True]):
                    same_reason_failures.append([(r.status_code,r.json()) for r in responses])
            else:
                assert len(successes)==1, [(r.status_code,r.text) for r in responses]
                rejected,=[r for r in responses if r.status_code!=200]
                assert rejected.status_code in (409,422), rejected.text
            assert successes, [(r.status_code,r.text) for r in responses]
            successor=successes[0]["id"]
            assert successor!=rid and all(r["supersedes_id"]==rid for r in successes)
            latest=ok(c,"GET","bank/reconciliation",params=params(b,sid))
            assert latest["id"]==successor and [r["id"] for r in latest["history"]]==[rid]
            assert snapshot(c,b)==before
            # Read the real version chain from the same test-owned physical database.
            # No repair/seed is performed during verification, and the file is read-only.
            uri=(c.synthetic_workspace / "inventory.db").as_uri()+"?mode=ro"
            with closing(sqlite3.connect(uri,uri=True)) as db:
                versions=db.execute("SELECT id,supersedes_id,superseded_by_id,statement_id "
                    "FROM bank_reconciliations WHERE account_id=? AND bank_account_id=? AND period=? ORDER BY id",
                    (int(c.headers["X-Account-ID"]),b,"2026-08")).fetchall()
            assert versions==[(rid,None,successor,sid),(successor,rid,None,sid)],versions
            # A completed original must be read back rather than create another version.
            winner=next(r for r in responses if r.status_code==200)
            win_reason=reasons[responses.index(winner)]
            replay=ok(c,"POST",f"bank/reconciliation/{rid}/revise",json={"reason":win_reason})
            assert replay["id"]==successor and replay["idempotent_replay"] and snapshot(c,b)==before
            logger.info('%s %s %s %s', "CONCURRENT_REVISION", "same" if identical else "different", [r.status_code for r in responses], "exactly_two_versions")
    assert not same_reason_failures, same_reason_failures


def browser_probe_report_05_06():
    """Actual built frontend with real authenticated bank HTTP; optional Chromium path."""
    from playwright.sync_api import sync_playwright,expect
    executable=os.environ.get("REPAIR_TEST_CHROMIUM")
    with isolated() as c:
        b=new(c,"合成网页手续费");entry(c,b,100,"2026-07-22")
        s=ok(c,"POST","bank/statement",json={"bank_account_id":b,"period_start":"2026-08-01","period_end":"2026-08-31",
          "opening_balance":"100","closing_balance":"70","basis_source_type":"system_query","basis_source_detail":"两条真实合成原件","basis_confirmed":True,
          "lines":[{"transaction_date":"2026-08-05","amount":"-20","description":"COFFEE SHOP"},{"transaction_date":"2026-08-07","amount":"-10","description":"银行转账手续费"}]})["id"]
        fee_scope=dict(c.headers)
        b2=new(c,"合成网页利息更正");s2=statement(c,b2,0,20,20,"活期季度息")
        old=ok(c,"POST","bank/reconcile",params=params(b2,s2));entry(c,b2,20,"2026-08-05")
        revision_scope=dict(c.headers)
        url=str(c.base_url).removesuffix("/api/")
        user,password=c.synthetic_login
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,**({"executable_path":executable} if executable else {}))
            page=browser.new_page(viewport={"width":1440,"height":980})
            page.set_default_timeout(15000)
            errors=[];page.on("pageerror",lambda e:errors.append(str(e)))
            try:
                page.goto(url,wait_until="domcontentloaded")
                page.get_by_placeholder("用户名",exact=True).fill(user)
                page.get_by_placeholder("密码",exact=True).fill(password)
                with page.expect_response(lambda r:"/api/auth/login" in r.url) as login:
                    page.locator(".login-btn").click()
                assert login.value.status==200
                page.wait_for_timeout(700)
                def select(name):
                    pick=page.locator(".side-acct .el-select")
                    pick.click();page.get_by_role("option",name=name,exact=True).click()
                    expect(page.locator(".side-acct")).to_contain_text(name)
                    page.goto(url+"/bank-reconcile?period=2026-08",wait_until="domcontentloaded")
                select("合成网页手续费")
                run=page.get_by_role("button",name="执行对账",exact=True)
                expect(run).to_be_enabled()
                with page.expect_response(lambda r:r.request.method=="POST" and "/api/bank/reconcile?" in r.url) as reply:run.click()
                assert reply.value.status==200,reply.value.text()
                fee_row=page.locator("tr").filter(has_text="银行转账手续费")
                expect(fee_row).to_have_count(1)
                generate=page.get_by_role("button",name="生成补录凭证",exact=True)
                expect(generate).to_be_disabled()
                fee_row.get_by_role("button",name="逐行确认银行手续费").click()
                box=page.locator(".el-message-box")
                expect(box).to_be_visible()
                box.locator("textarea").fill("已核实合成银行原回单确为银行自身转账手续费")
                with page.expect_response(lambda r:r.request.method=="POST" and "/confirm-fee" in r.url) as reply:
                    box.get_by_role("button",name="确定").click()
                assert reply.value.status==200,reply.value.text()
                expect(generate).to_be_enabled()
                with page.expect_response(lambda r:r.request.method=="POST" and "/generate-entry" in r.url) as reply:generate.click()
                assert reply.value.status==200 and reply.value.json()["generated"]==1,reply.value.text()
                c.headers.update(fee_scope);assert float(snapshot(c,b)[0])==90
                logger.info('%s', "BROWSER_FEE_CONFIRMED_ONE_NO_COFFEE")
                select("合成网页利息更正")
                expect(page.get_by_test_id("reconcile-legacy-pending")).to_be_visible()
                page.get_by_test_id("reconcile-statement-select").click()
                originals = page.locator(".el-select-dropdown__item:visible")
                expect(originals).to_have_count(1)
                originals.first.click()
                revise=page.get_by_role("button",name="更正重算（保留原表）",exact=True)
                expect(revise).to_be_enabled();revise.click()
                box=page.locator(".el-message-box")
                expect(box).to_be_visible();box.locator("textarea").fill("已核对补录原银行结息，保留原调节表")
                with page.expect_response(lambda r:r.request.method=="POST" and "/revise" in r.url) as reply:
                    box.get_by_role("button",name="确定").click()
                assert reply.value.status==200,reply.value.text();sid=reply.value.json()["id"]
                assert sid!=old["id"]
                expect(page.get_by_text("调节表历史版本（只读）",exact=True)).to_be_visible()
                confirm=page.get_by_role("button",name="确认调节表",exact=True);expect(confirm).to_be_enabled()
                with page.expect_response(lambda r:r.request.method=="POST" and f"/reconciliation/{sid}/confirm" in r.url) as reply:confirm.click()
                assert reply.value.status==200,reply.value.text()
                c.headers.update(revision_scope);assert ok(c,"GET","bank/reconciliation",params=params(b2,s2))["status"]=="confirmed"
                assert not errors,errors
                logger.info('%s %s %s', "BROWSER_REVISION_HISTORY_AND_CONFIRM", old["id"], sid)
            finally:browser.close()


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--browser" in sys.argv:browser_probe_report_05_06()
    elif "--concurrency" in sys.argv:test_report_06_revise_concurrent_requests()
    else:test_report_05_and_06()
