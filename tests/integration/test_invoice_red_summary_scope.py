"""Read-only P1 witness: actual scope and historical red-summary relation."""
from decimal import Decimal as D
import logging

import pytest

from models import Invoice, InvoiceItem
from models_finance import AccountMove
from finance_integration import get_existing_ledger_id
from test_support.auth import ensure_test_user, test_auth_headers as _test_auth_headers
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_report_trace_invoice_master_scope import _sale
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import _another_book, _ok, _scope

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _detail(client,scope,invoice_id):
    return client.get(f"/api/invoices/{invoice_id}",headers=scope)


def _one_book_member(client,db,book,other_book,username):
    # Real stored principal and actual membership; this actor has no right to
    # read the other ledger even after switching header identities. No bypass.
    selected_id=int(book["X-Account-ID"])
    user=ensure_test_user(db,account_id=selected_id,username=username,role="user")
    assert user.role=="user"
    token=_test_auth_headers(db=db,username=username)
    assert token.get("Authorization","").startswith("Bearer ")
    visible=_ok(client.get("/api/accounts",headers=token))
    assert [record["id"] for record in visible]==[selected_id]
    selected,=visible
    assert selected["ledger_uid"]==book["X-Ledger-UID"]
    assert selected["membership_generation"] not in (None,"","workspace_admin")
    member={**book,**token,"X-Ledger-Grant":selected["membership_generation"]}
    denied=client.get("/api/invoices",headers={**other_book,**token})
    assert denied.status_code==403 and denied.json()["error"]["code"]=="ACCOUNT_ACCESS_DENIED"
    return member


def _blue_no_red(client,scope,facts):
    value=_ok(_detail(client,scope,facts["invoice_id"]))
    line,=value["items"]
    assert value["id"]==facts["invoice_id"] and value["is_red_invoice"] is False
    assert D(str(line["red_applied_with_tax"]))==0
    assert D(str(line["remaining_with_tax"]))==facts["net"]*D("1.01")
    assert D(str(value["remaining_with_tax"]))==facts["net"]*D("1.01")
    return value


def _post_real_allowance(client,db,scope,facts):
    blue=db.get(Invoice,facts["invoice_id"])
    item,=blue.items
    net,tax,gross=D("-50.00"),D("-0.50"),D("-50.50")
    response=_ok(client.post("/api/invoices/quick",headers=scope,json={
        "is_red_invoice":True,"related_original_invoice_id":blue.id,"direction":"out",
        "invoice_type":"ordinary","invoice_no":"SYNTH-RED-REVIEW-B-2026",
        "certification_status":"n_a","counterparty_name":blue.counterparty_name,
        "seller_name":blue.seller_name,"buyer_name":blue.buyer_name,"issue_date":"2026-03-20",
        "tax_rate":"0.01","amount_without_tax":str(net),"tax_amount":str(tax),
        "amount_with_tax":str(gross),"change_type":"allowance","change_date":"2026-03-20",
        "items":[{"original_invoice_item_id":item.id,"product_id":item.product_id,
            "quantity":0,"unit_price":str(item.unit_price_l1),"tax_rate":"0.01",
            "amount_without_tax":str(net),"tax_amount":str(tax),"amount_with_tax":str(gross)}],
    }))
    red_id=response["data"]["id"]
    _ok(client.post(f"/api/invoices/{blue.id}/reverse",headers=scope,json={
        "red_invoice_id":red_id,"reason":"合成实际销售折让原票，明确不自动退款"}))
    db.rollback()
    red=db.query(Invoice).filter_by(id=red_id,account_id=facts["account_id"]).one()
    assert red.booked_date_l1 is not None and red.related_original_invoice_id==facts["invoice_id"]
    redline,=red.items
    assert redline.original_invoice_item_id==facts["item_id"]
    move=db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db,facts["account_id"]),
        source_type="invoice",source_id=red.id,state="posted",is_reversal=False).one()
    assert D(str(move.amount_total_l2))==D("50.50")
    return red.id,redline.id,move.id


@pytest.mark.parametrize("damage",["foreign-red-line","foreign-original-header"])
def test_invoice_red_summary_refuses_cross_book_historical_relations(client,db,fresh_tables,damage):
    a=_scope(client)
    b=_another_book(client,a,f"red-read-{damage}")
    own=_sale(client,db,a,"A",D("100.00"))
    foreign=_sale(client,db,b,"B",D("301.00"))
    initial=_blue_no_red(client,a,own)
    blue_b=_blue_no_red(client,b,foreign)
    foreign_red,redline,voucher_id=_post_real_allowance(client,db,b,foreign)
    still_a=_blue_no_red(client,a,own)
    assert still_a==initial
    actual_red=_ok(_detail(client,b,foreign_red))
    assert actual_red["original_invoice_no"]==blue_b["invoice_no"]
    assert D(str(actual_red["amount_with_tax"]))==D("-50.50")
    after_b=_ok(_detail(client,b,foreign["invoice_id"]))
    assert D(str(after_b["items"][0]["red_applied_with_tax"]))==D("50.50")
    denied=_detail(client,a,foreign_red)
    assert denied.status_code==404 and denied.json()["error"]["code"]=="INVOICE_NOT_FOUND"
    # Use a separately authorized non-admin on exactly one ledger for the
    # actual leak probe, not an administrator who is entitled to both books.
    if damage=="foreign-red-line":
        member=_one_book_member(client,db,a,b,"synthetic-red-scope-a-only")
        target_before=own["invoice_id"]; foreign_direct=foreign_red
        assert _blue_no_red(client,member,own)==initial
    else:
        member=_one_book_member(client,db,b,a,"synthetic-red-scope-b-only")
        target_before=foreign_red; foreign_direct=own["invoice_id"]
        assert _ok(_detail(client,member,target_before))==actual_red
    denied_direct=_detail(client,member,foreign_direct)
    assert denied_direct.status_code==404 and denied_direct.json()["error"]["code"]=="INVOICE_NOT_FOUND"
    listed_before=_ok(client.get("/api/invoices",headers=member))
    assert target_before in {row["id"] for row in listed_before["items"]}
    assert foreign_direct not in {row["id"] for row in listed_before["items"]}
    other_member = (_one_book_member(client,db,b,a,"synthetic-red-line-b-only")
                    if damage=="foreign-red-line" else None)
    db.rollback()
    original_engine=db.get_bind()
    original=_physical_snapshot(original_engine)
    if damage=="foreign-red-line":
        broken=db.get(InvoiceItem,redline)
        assert broken.original_invoice_item_id==foreign["item_id"]!=own["item_id"]
        field="original_invoice_item_id";replacement=own["item_id"]
        target=own["invoice_id"];scope=member
    else:
        broken=db.get(Invoice,foreign_red)
        assert broken.related_original_invoice_id==foreign["invoice_id"]!=own["invoice_id"]
        field="related_original_invoice_id";replacement=own["invoice_id"]
        target=foreign_red;scope=member
    cls=type(broken);row_id=broken.id
    db.load_history((broken,{field:replacement}))
    assert db.get_bind() is not original_engine
    assert _physical_snapshot(original_engine)==original
    assert getattr(db.get(cls,row_id),field)==replacement
    assert db.get(AccountMove,voucher_id).source_id==foreign_red
    with db.get_bind().connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    db.rollback()
    # Historical copy gets genuine test login on its own engine; warm it
    # prior to strict all-table snapshot, not an exclusion of auth/audit.
    assert _test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
    assert _scope(client)==a and _scope(client,foreign["account_id"])==b
    # The actual copied user's scope remains limited to the original one ledger.
    # Warm auth and test discovery before measuring every physical table.
    visible=_ok(client.get("/api/accounts",headers={"Authorization":member["Authorization"]}))
    assert [row["id"] for row in visible]==[int(member["X-Account-ID"])]
    assert visible[0]["membership_generation"]==member["X-Ledger-Grant"]
    before=_physical_snapshot(db.get_bind())
    response=_detail(client,scope,target)
    listed=client.get("/api/invoices",headers=scope)
    # The red document itself must not expose a foreign original line either.
    extra = []
    if other_member is not None:
        extra = [_detail(client,other_member,foreign_red),
                 client.get("/api/invoices",headers=other_member)]
    assert _physical_snapshot(db.get_bind())==before
    assert _physical_snapshot(original_engine)==original
    observed={"damage":damage,"http":response.status_code,"list_http":listed.status_code}
    if response.status_code==200:
        payload=response.json()
        observed.update(original_no=payload["original_invoice_no"],
            header_remaining=payload["remaining_with_tax"], header_applied=payload["red_applied_with_tax"],
            item_applied=payload["items"][0]["red_applied_with_tax"],
            item_remaining=payload["items"][0]["remaining_with_tax"])
    logger.info("SYNTHETIC_RED_SUMMARY_WRONG_SOURCE %r",observed)
    for rejected in (response,listed,*extra):
        assert rejected.status_code==409,observed
        assert rejected.json()["error"]["code"]=="DATA_INTEGRITY_ERROR",rejected.text
        # Error must not include the other account's actual invoice number.
        foreign_no = initial["invoice_no"] if damage=="foreign-original-header" else blue_b["invoice_no"]
        assert foreign_no not in rejected.text
