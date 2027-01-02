"""Real HTTP/SDK source proof: personal advance red invoices and cancellations must not guess liability."""
import asyncio
import json
import logging
from decimal import Decimal

import pytest
from mcp import types

import models
from commands import confirmation
from finance_integration import get_existing_ledger_id
from helpers import get_entity_id, make_headers
from models_finance import AccountMove
from test_support.auth import test_auth_headers as authenticated_test_headers
from tests.integration.test_purchase_invoice_linked_advance_result import (
    _key, _physical, _snapshot, _lines, _purchase,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _call(name, args):
    from mcp_server.server import server

    handler = server.request_handlers[types.CallToolRequest]
    reply = asyncio.run(handler(types.CallToolRequest(
        params=types.CallToolRequestParams(name=name, arguments=dict(args)))))
    reply = getattr(reply, "root", reply)
    body = json.loads(reply.content[0].text)
    assert bool(reply.isError) == ("error" in body), body
    return body


def _red(client, db, h, blue, pid, full, *, red_date="2026-06-02"):
    item, = blue.items
    qty = 4 if full else 1
    amount = -25 * qty
    payload = {
        "invoice_no": _key("SOURCE-RED"), "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.00", "tax_amount": "0.00", "amount_with_tax": str(amount),
        "counterparty_name": blue.counterparty_name, "seller_name": blue.seller_name, "buyer_name": blue.buyer_name,
        "issue_date": red_date, "is_red_invoice": True, "related_original_invoice_id": blue.id,
        "change_type": "correction" if full else "return", "certification_status": "n_a",
        "items": [{"product_id": pid, "quantity": qty, "unit_price": "25.00", "tax_rate": "0",
                   "amount_without_tax": str(amount), "tax_amount": "0",
                   "amount_with_tax": str(amount), "original_invoice_item_id": item.id}]}
    if not full:
        payload["change_date"] = red_date
    response = client.post("/api/invoices/quick", headers=h, json=payload)
    assert response.status_code == 200, response.text
    db.expire_all()
    red = db.get(models.Invoice, get_entity_id(response.json()))
    assert red.related_original_invoice_id == blue.id and red.booked_date_l1 is None
    assert red.amount_with_tax_l1 == amount and red.review_status_l1 == "confirmed"
    return red.id


def _other_account(client, aid):
    result = client.post("/api/accounts", headers=make_headers(account_id=aid), json={
        "name": "独立虚构外账", "type": "company", "code": _key("other"),
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
    assert result.status_code == 200, result.text
    other = result.json()["id"]
    assert other != aid
    return other


def _history(db, *documents):
    original = db.get_bind()
    before = _snapshot(db)
    db.load_history(*documents)
    assert db.get_bind() is not original
    assert _physical(original) == before
    return original, before


def _advance_rows(db):
    return [(row.id, row.account_id, row.settled_entity_id, row.advancer_name, str(row.amount_l2), row.is_reversed)
            for row in db.query(models.PersonalAdvance).order_by(models.PersonalAdvance.id)]


@pytest.mark.parametrize("case", ["company", "private_full_same_day", "active", "missing", "reversed", "foreign", "duplicate", "null_state"])
def test_red_purchase_liability_source_is_not_guessed(client, db, fresh_tables, monkeypatch, case):
    h, blue, order, pid, original, advance = _purchase(client, db, "company" if case == "company" else "private_advance")
    aid, blue_id, oid, mid = order.account_id, blue.id, order.id, original.id
    adid = advance.id if advance is not None else None
    full = case.startswith("private_full")
    red_date = "2026-06-01" if full else "2026-06-02"
    redid = _red(client, db, h, blue, pid, full, red_date=red_date)
    original_engine = db.get_bind()
    historical = None
    if case == "missing":
        historical = _history(db, (advance, None))
        assert db.get(models.PersonalAdvance, adid) is None
    elif case == "reversed":
        historical = _history(db, (advance, {"is_reversed": True, "reversed_at": advance.advance_date_l1}))
        assert db.get(models.PersonalAdvance, adid).is_reversed
    elif case == "null_state":
        historical = _history(db, (advance, {"is_reversed": None}))
        assert db.get(models.PersonalAdvance, adid).is_reversed is None
    elif case == "foreign":
        other = _other_account(client, aid)
        historical = _history(db, (advance, {"account_id": other}))
        assert db.get(models.PersonalAdvance, adid).account_id == other
    elif case == "duplicate":
        _, _, extra_order, _, _, extra = _purchase(client, db, "private_advance")
        assert extra_order.id != oid and extra.id != adid
        extra_id = extra.id
        historical = _history(db, (advance, {"is_reversed": True, "reversed_at": advance.advance_date_l1}),
                              (extra, {"settled_entity_id": oid}))
        rows = db.query(models.PersonalAdvance).filter_by(
            account_id=aid, settled_entity_type="purchase_order", settled_entity_id=oid).order_by(models.PersonalAdvance.id).all()
        assert [(r.id, r.is_reversed) for r in rows] == [(adid, True), (extra_id, False)]
    else:
        assert case in {"company", "private_full_same_day", "active"}
        if case == "company":
            assert adid is None and advance is None
        else:
            assert adid is not None
            assert advance.account_id == aid and advance.settled_entity_id == oid
            assert advance.amount_l1 is None and advance.amount_l2 == Decimal(100)
            assert advance.is_reversed is False
    # After a historical-copy switch, the test token is explicitly issued for
    # that copy. Actual authority and session selection still run normally.
    auth = authenticated_test_headers(db=db, account_id=aid)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].split(" ", 1)[1])
    from mcp_server import account_context
    monkeypatch.delenv("MCP_ACCOUNT_ID", raising=False)
    account_context.init_default_account()
    try:
        discovered = _call("get_connection_context", {})
        book = next(x for x in discovered["accounts"] if x["id"] == aid)
        selected = _call("set_current_account", {"account_id": aid, "instance_id": discovered["identity"]["instance_id"], "ledger_uid": book["ledger_uid"]})
        assert selected["ok"]
        before = _snapshot(db)
        old_pa = _advance_rows(db)
        reason = "合成已明确原票和实际退货或更正"
        preview = _call("reverse_invoice", {"invoice_id": blue_id, "red_invoice_id": redid, "reason": reason, "dry_run": True})
        assert _snapshot(db) == before, preview
        assert confirmation.is_auto_confirmed()
        response = client.post(f"/api/invoices/{blue_id}/reverse", headers=h, json={"red_invoice_id": redid, "reason": reason})
        after = _snapshot(db)
        red = db.get(models.Invoice, redid)
        stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
        moves = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, aid), source_type="invoice", source_id=redid, state="posted").all()
        actual = [_lines(db, row) for row in moves]
        new_pa = _advance_rows(db)
        observed = {"case": case, "preview": preview, "http": response.status_code,
                    "code": response.json().get("error", {}).get("code"), "unchanged": before == after,
                    "red_booked": str(red.booked_date_l1), "gl": actual,
                    "stock": [stock.quantity_l4, stock.total_value_l4], "before_pa": old_pa, "after_pa": new_pa}
        logger.info("RED_SOURCE_PROBE=%s", json.dumps(observed, default=str, ensure_ascii=False, sort_keys=True))
        if historical is not None:
            assert case in {"missing", "reversed", "null_state", "foreign", "duplicate"}
            assert _physical(historical[0]) == historical[1]
            assert db.get_bind() is not original_engine
        else:
            assert case in {"company", "private_full_same_day", "active"}
            assert db.get_bind() is original_engine
        if case == "company":
            assert preview["ok"] and preview["dry_run"]
            assert response.status_code == 200, response.text
            assert actual == [{"2202": Decimal(25), "1405": Decimal(-25)}]
            assert stock.quantity_l4 == 3 and stock.total_value_l4 == 75
        elif full:
            assert preview["ok"] and preview["dry_run"]
            assert response.status_code == 200, response.text
            reversal = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, aid), reversed_entry_id=mid, state="posted", is_reversal=True).one()
            assert reversal.date_l1.isoformat() == red_date
            assert _lines(db, reversal) == {"2241": Decimal(100), "1405": Decimal(-100)}
            assert stock.quantity_l4 == 0 and stock.total_value_l4 == 0
            assert db.get(models.PersonalAdvance, adid).is_reversed
        else:
            # An active private advance needs a formal correction, and an
            # unprovable historical source must not post any return at all.
            # The observed diagnostic above already records any erroneous new
            # journal or stock effect; never condition the pass on HTTP 200.
            expected = "VALIDATION_ERROR" if case == "active" else "TRUTH_SOURCE_FIELD_MISSING"
            assert (preview.get("error", {}).get("code"), response.status_code,
                    observed["code"], before == after) == (expected, 422, expected, True), observed
            assert red.booked_date_l1 is None and not moves
            assert stock.quantity_l4 == 4 and stock.total_value_l4 == 100 and old_pa == new_pa
            if case != "active":
                cancel=client.post(f"/api/purchases/{oid}/cancel",headers=h)
                assert cancel.status_code==422 and cancel.json()["error"]["code"]=="TRUTH_SOURCE_FIELD_MISSING",cancel.text
                assert _snapshot(db)==before
                assert _physical(historical[0])==historical[1]
                logger.info("CANCEL_SOURCE_PROBE=%s", json.dumps({"case":case,"http":cancel.status_code,
                    "code":cancel.json()["error"]["code"],"unchanged":True},ensure_ascii=False,sort_keys=True))
            else:
                # This is the verified still-active original debt, not a
                # missing or ambiguous historical source.
                assert historical is None and db.get_bind() is original_engine
                still_active = db.get(models.PersonalAdvance, adid)
                assert still_active.account_id == aid and still_active.settled_entity_id == oid
                assert still_active.amount_l2 == Decimal(100) and still_active.is_reversed is False
    finally:
        account_context.init_default_account()



def test_private_purchase_cancellation_closes_verified_original_without_duplicate_voucher(client, db, fresh_tables):
    h, _, order, pid, original, advance = _purchase(client, db, "private_advance")
    aid, oid, mid, adid = order.account_id, order.id, original.id, advance.id
    result=client.post(f"/api/purchases/{oid}/cancel",headers=h)
    assert result.status_code==200,result.text
    db.expire_all()
    reversal=db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db,aid),reversed_entry_id=mid,
        is_reversal=True,state="posted").one()
    assert reversal.date_l1.isoformat()=="2026-06-01"
    assert _lines(db,reversal)=={"2241":Decimal(100),"1405":Decimal(-100)}
    assert db.get(models.PersonalAdvance,adid).is_reversed
    assert db.get(models.PurchaseOrder,oid).status=="cancelled"
    stock=db.query(models.Inventory).filter_by(account_id=aid,product_id=pid).one()
    assert stock.quantity_l4==0 and stock.total_value_l4==0
    assert not db.query(models.BankTransaction).filter_by(account_id=aid).count()
