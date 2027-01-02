"""Actual web API: inventory gain/loss approval, replay and transaction integrity."""
import logging
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
import secrets
import sys

import httpx
import pytest
logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from run_isolated_browser_tests import (
    OwnedTestWorkspace, ROOT, reserve_port, build_identity, start_child, wait_for_identity,
)


@contextmanager
def live_api(*,fail_after_approval=False):
    with OwnedTestWorkspace() as runtime:
        port = reserve_port()
        url = f"http://127.0.0.1:{port}"
        identity = build_identity(ROOT, runtime.root)
        log = runtime.root / "approval-probe.log"
        command=[sys.executable, "-m", "uvicorn", "main:app",
                 "--host", "127.0.0.1", "--port", str(port), "--timeout-keep-alive", "75"]
        if fail_after_approval:
            # Test-only fault after the real child handler has flushed its posted voucher.
            # No authorization, transaction, observer or application contract is bypassed.
            script = """
import sys
import main
from commands.product_commands import PostInventoryApprovalHandler
import uvicorn
real_handle=PostInventoryApprovalHandler.handle
failed=False
def fail_once(self,cmd,db):
    global failed
    result=real_handle(self,cmd,db)
    if not failed:
        failed=True
        raise RuntimeError('synthetic post-approval fault before commitment')
    return result
PostInventoryApprovalHandler.handle=fail_once
uvicorn.run(main.app,host='127.0.0.1',port=int(sys.argv[1]),timeout_keep_alive=75)
"""
            command=[sys.executable,"-c",script,str(port)]
        child = start_child(command,ROOT / "backend",runtime.environment(),log)
        try:
            wait_for_identity(child, url, dict(identity=identity, run_id=runtime.run_id), log)
            with httpx.Client(base_url=url+"/api/", headers={
                "X-Instance-ID": identity["instance_id"], "X-Operator":"user", "Connection":"close",
            }, trust_env=False, timeout=40) as api:
                auth=ok(api.post("auth/register", json={"username":"test"+uuid4().hex[:8],
                    "password":"T6-"+secrets.token_urlsafe(22),"taxpayer_type":"small_scale",
                    "urban_tax_rate_tier":"city"}))
                api.headers.update({"Authorization":"Bearer "+auth["access_token"]})
                yield api
        except BaseException:
            if log.exists():
                logger.error('%s', log.read_text(encoding="utf-8",errors="replace"))
            raise
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)


def ok(response):
    assert response.status_code==200, response.text
    return response.json()


def new_ledger(api):
    a=ok(api.post("accounts",json={"name":"合成盘点","code":"test"+uuid4().hex[:9],
        "type":"company","taxpayer_type":"small_scale","urban_tax_rate_tier":"city",
        "employee_count":1,"total_assets":0}))
    a=next(row for row in ok(api.get("accounts")) if row["id"]==a["id"])
    api.headers.update({"X-Account-ID":str(a["id"]),"X-Ledger-UID":a["ledger_uid"],
        "X-Ledger-Revision":str(a["lifecycle_revision"]),"X-Ledger-Grant":a["membership_generation"]})
    return a["id"]


def product(api):
    a=ok(api.post("products",json={"name":"合成商品","sku":"T"+uuid4().hex[:8],"min_stock":0,
        "unit":"件","purchase_price":60,"sale_price":100,"track_inventory":True,
        "category":"合成","initial_stock":0}))
    return a["id"] if "id" in a else a["entity_id"]


def get_moves(api):
    return ok(api.get("finance/journal/moves",params={"page_size":100}))["items"]


def get_inventory(api, p):
    return next(row for row in ok(api.get("inventory"))["items"] if row["product_id"]==p)


def approval(api,p,adj,day,direction):
    return api.post(f"inventory/{p}/approve",json={"adj_id":adj,"approve_date":day,
        "disposition":"gain" if direction=="gain" else "management","gain_account_code":"6601"})


def adjust_data(quantity, direction, simultaneous, day="2026-08-02"):
    result={"quantity":quantity,"adjust_date":day,"reason":"合成实盘","idempotency_key":uuid4().hex,
            "approved":simultaneous,"disposition":"gain" if direction=="gain" else "management",
            "gain_account_code":"6601"}
    if direction=="gain":
        result["unit_cost"]=60
    return result


@pytest.mark.parametrize("direction",["gain","loss"])
@pytest.mark.parametrize("simultaneous",[False,True])
def test_actual_inventory_approval_replay(direction,simultaneous):
    with live_api() as api:
        new_ledger(api)
        p=product(api)
        if direction=="loss":
            before=ok(api.put(f"inventory/{p}",json=adjust_data(5,"gain",True,"2026-08-01")))
            assert Decimal(str(before["quantity"]))==5
        starting=len(get_moves(api))
        initial_moves=get_moves(api)
        invalid=adjust_data(3,direction,True)
        invalid["disposition"]="management" if direction=="gain" else "gain"
        rejected=api.put(f"inventory/{p}",json=invalid)
        assert rejected.status_code in (409,422),rejected.text
        assert get_moves(api)==initial_moves
        assert ok(api.get(f"inventory/{p}/adjustment-by-key",
                          params={"idempotency_key":invalid["idempotency_key"]}))["found"] is False
        data=adjust_data(3,direction,simultaneous)
        first=ok(api.put(f"inventory/{p}",json=data))
        adj=first["adjustment_id"]
        assert Decimal(str(first["quantity"]))==3
        expect=Decimal("180" if direction=="gain" else "120")
        original=ok(api.get(f"inventory/{p}/adjustments/{adj}"))
        assert Decimal(original["original_receipt"]["amount"])==expect
        assert len(get_moves(api))==starting+(2 if simultaneous else 1)
        if not simultaneous:
            snapshot=get_moves(api)
            wrong=approval(api,p,adj,"2026-08-01",direction)
            assert wrong.status_code in (409,422), wrong.text
            assert get_moves(api)==snapshot
            assert Decimal(str(get_inventory(api,p)["quantity"]))==3
            approved=ok(approval(api,p,adj,data["adjust_date"],direction))
            assert Decimal(str(approved["amount"]))==expect
        state=ok(api.get(f"inventory/{p}/adjustments/{adj}"))
        voucher=state["current"]["approval_voucher_id"]
        assert voucher is not None
        move=ok(api.get(f"finance/journal/moves/{voucher}"))
        assert {line["account_code"]:(Decimal(str(line["debit"])),Decimal(str(line["credit"])))
                for line in move["lines"]}==({
            "1901":(expect,Decimal(0)),"6601":(Decimal(0),expect)
        } if direction=="gain" else {
            "1901":(Decimal(0),expect),"6601":(expect,Decimal(0))
        })
        assert any(m["id"]==voucher and m["move_type"]==f"inventory_{direction}_approved" and
                   m["state"]=="posted" for m in get_moves(api))
        snapshot=get_moves(api)
        retry=ok(api.put(f"inventory/{p}",json=data))
        assert retry["idempotent_replay"] is True and retry["adjustment_id"]==adj
        duplicate=approval(api,p,adj,data["adjust_date"],direction)
        assert duplicate.status_code==409 and duplicate.json()["error"]["code"]=="INVENTORY_ADJUSTMENT_ALREADY_APPROVED",duplicate.text
        assert get_moves(api)==snapshot
        assert Decimal(str(get_inventory(api,p)["quantity"]))==3
        changed=api.put(f"inventory/{p}",json={**data,"quantity":4})
        assert changed.status_code in (409,422)
        assert get_moves(api)==snapshot
        reversed_result=ok(api.post(f"inventory/{p}/adjustments/{adj}/reverse",
                                   json={"reason":"合成原单冲回"}))
        assert reversed_result["current"]["reversed"] is True
        assert reversed_result["current"]["posting_status"]=="reversed"
        assert Decimal(str(get_inventory(api,p)["quantity"]))==(0 if direction=="gain" else 5)
        assert len(get_moves(api))==starting+4
        snapshot=get_moves(api)
        assert api.post(f"inventory/{p}/adjustments/{adj}/reverse",
                        json={"reason":"不重复冲回"}).status_code in (409,422)
        assert get_moves(api)==snapshot


def test_closed_inventory_period_is_not_modified():
    with live_api() as api:
        aid=new_ledger(api)
        p=product(api)
        ok(api.post(f"accounts/{aid}/qualification-facts",json={
            "caliber":"prepayment","year":2026,"quarter":3,"employee_count":1,
            "asset_input_value":"10000","asset_input_unit":"元","industry_restricted":False,
            "industry_source":"合成行业依据","small_micro_declared":True,
            "source_file":"合成季度表","source_location":"第3页","verify_status":"qualified",
        }))
        first=ok(api.put(f"inventory/{p}",json=adjust_data(3,"gain",True)))
        adj=first["adjustment_id"]
        closed=ok(api.post("finance/month-close",json={"period":"2026-08","require_confirm":True}))
        assert closed is not None
        before=get_moves(api)
        changed=api.put(f"inventory/{p}",json=adjust_data(5,"gain",True))
        assert changed.status_code==409 and changed.json()["error"]["code"]=="PERIOD_CLOSED", changed.text
        reversed_result=api.post(f"inventory/{p}/adjustments/{adj}/reverse",json={"reason":"已结期不准改写"})
        assert reversed_result.status_code==409 and reversed_result.json()["error"]["code"]=="PERIOD_CLOSED",reversed_result.text
        assert get_moves(api)==before
        assert Decimal(str(get_inventory(api,p)["quantity"]))==3



@pytest.mark.parametrize("simultaneous",[True,False])
def test_actual_approval_fault_rolls_back_whole_business(simultaneous):
    with live_api(fail_after_approval=True) as api:
        new_ledger(api)
        p=product(api)
        data=adjust_data(3,"gain",simultaneous)
        if simultaneous:
            failed=api.put(f"inventory/{p}",json=data)
            assert failed.status_code==500,failed.text
            assert get_moves(api)==[]
            assert ok(api.get(f"inventory/{p}/adjustment-by-key",
                              params={"idempotency_key":data["idempotency_key"]}))["found"] is False
            rows=ok(api.get("inventory"))["items"]
            assert all(Decimal(str(row["quantity"]))==0 for row in rows)
            recovered=ok(api.put(f"inventory/{p}",json=data))
            assert Decimal(str(recovered["quantity"]))==3
            assert len(get_moves(api))==2
            assert ok(api.put(f"inventory/{p}",json=data))["idempotent_replay"] is True
        else:
            first=ok(api.put(f"inventory/{p}",json=data))
            adj=first["adjustment_id"]
            before=get_moves(api)
            failed=approval(api,p,adj,data["adjust_date"],"gain")
            assert failed.status_code==500,failed.text
            assert get_moves(api)==before
            state=ok(api.get(f"inventory/{p}/adjustments/{adj}"))
            assert state["current"]["approval_voucher_id"] is None
            assert Decimal(str(get_inventory(api,p)["quantity"]))==3
            ok(approval(api,p,adj,data["adjust_date"],"gain"))
            assert len(get_moves(api))==2


def test_web_attempt_recovers_after_fault_without_new_original():
    with live_api(fail_after_approval=True) as api:
        new_ledger(api)
        p=product(api)
        path="business-attempts/inventory_adjust"
        data=adjust_data(3,"gain",True)
        del data["idempotency_key"]  # Web attempt owns the immutable original key.
        attempt=ok(api.post(path,json={**data,"product_id":p}))["attempt"]
        original_id=attempt["attempt_id"]
        execute=f"{path}/{original_id}/execute"
        assert api.post(execute).status_code==500
        after=ok(api.get(path))["attempt"]
        assert after["attempt_id"]==original_id and after["state"]=="reserved"
        premature=api.delete(f"{path}/{original_id}",params={"disposition":"acknowledge_recorded"})
        assert premature.status_code in (409,422),premature.text
        assert ok(api.get(path))["attempt"]["attempt_id"]==original_id
        assert get_moves(api)==[]
        assert all(Decimal(str(row["quantity"]))==0 for row in ok(api.get("inventory"))["items"])
        assert ok(api.post(execute))["replay"] is False
        settled=ok(api.get(path))["attempt"]
        assert settled["attempt_id"]==original_id and settled["state"]=="committed"
        assert settled["receipt"]["current"]["posting_status"]=="posted"
        gain=settled["receipt"]["original_receipt"]
        assert Decimal(gain["amount"])==Decimal("180") and gain["approval_voucher_id"] is not None
        assert ok(api.post(execute))["replay"] is True
        assert len(get_moves(api))==2
        assert Decimal(str(get_inventory(api,p)["quantity"]))==3
        ok(api.delete(f"{path}/{original_id}",params={"disposition":"acknowledge_recorded"}))
        # A second independent actual web attempt reduces inventory by 2.
        data=adjust_data(1,"loss",True)
        del data["idempotency_key"]
        loss_attempt=ok(api.post(path,json={**data,"product_id":p}))["attempt"]
        loss_execute=f"{path}/{loss_attempt['attempt_id']}/execute"
        assert ok(api.post(loss_execute))["replay"] is False
        loss=ok(api.get(path))["attempt"]["receipt"]["original_receipt"]
        assert Decimal(loss["amount"])==Decimal("120") and loss["approval_voucher_id"] is not None
        assert ok(api.post(loss_execute))["replay"] is True
        assert len(get_moves(api))==4
        assert Decimal(str(get_inventory(api,p)["quantity"]))==1


def test_real_stock_cost_sequence_preserves_last_cent():
    with live_api() as api:
        new_ledger(api)
        p=product(api)
        checks=(
            (2,"gain","10.01","20.02","20.02"),
            (3,"gain","10.00","10.00","30.02"),
            (2,"loss",None,"10.01","20.01"),
            (1,"loss",None,"10.01","10.00"),
            (0,"loss",None,"10.00","0.00"),
        )
        for n,(quantity,direction,cost,actual,value) in enumerate(checks,1):
            data=adjust_data(quantity,direction,True,f"2026-08-{n:02d}")
            if cost is not None:
                data["unit_cost"]=cost
            result=ok(api.put(f"inventory/{p}",json=data))
            state=ok(api.get(f"inventory/{p}/adjustments/{result['adjustment_id']}"))
            assert Decimal(state["original_receipt"]["amount"])==Decimal(actual)
            assert Decimal(state["current"]["total_value"])==Decimal(value)
            assert Decimal(state["current"]["quantity"])==Decimal(quantity)
            assert state["current"]["posting_status"]=="posted"
        assert len(get_moves(api))==10
