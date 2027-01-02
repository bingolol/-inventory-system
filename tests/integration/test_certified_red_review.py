"""Certified input red invoice review: actual authorized synthetic HTTP and GL."""
from datetime import date
from decimal import Decimal as D
import pytest

import models
from account_codes import VAT_INPUT, INVENTORY_GOODS, ACCOUNTS_PAYABLE
from factories import api_create_product
from finance_integration import get_existing_ledger_id
from helpers import get_account_id
from models_finance import AccountMove, VATDeclaration
from services.accounting_periods import is_period_closed
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_purchase_red_cascade_partial_return import (
    _purchase_with_certified_special, _move_amounts,
)
from tests.integration.test_red_invoice_lines import _business_rows, _post_red, _red_items, _reverse
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import _another_book, _scope

pytestmark = pytest.mark.integration
DAY = date(2026, 6, 20)
EVIDENCE = {"invoices", "invoice_items", "audit_logs"}


def _financial(db):
    return tuple((name, rows) for name, rows in _business_rows(db) if name not in EVIDENCE)


def _read(client, identity):
    response = client.get(f"/api/invoices/{identity}", headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()


def _assert_red_state(client, db, red_id, blue_id, *, expected, reason=None):
    data = _read(client, red_id)
    assert data["id"] == red_id and data["related_original_invoice_id"] == blue_id
    assert data["review_status"] == expected and data["booked_date"] is None, data
    if reason is not None:
        assert data["review_reason"] == reason, data
    row = db.get(models.Invoice, red_id)
    db.refresh(row)
    assert row.review_status_l1 == expected and row.booked_date_l1 is None
    assert row.related_original_invoice_id == blue_id
    return data


def _setup(client, db, deductible):
    _switch_to_general(client)
    pid, _ = api_create_product(client, _headers(), name=f"合成原专票库存-{deductible}")
    blue, order_id = _purchase_with_certified_special(
        client, db, pid, quantity=3, deductible=deductible)
    order = db.get(models.PurchaseOrder, order_id)
    aid = get_account_id()
    assert order.account_id == aid and order.input_tax_deducted_l1 is deductible
    original_line, = blue.items
    assert original_line.product_id == pid and original_line.quantity_l1 == 3
    assert (original_line.total_price_l1, original_line.tax_amount_l1,
            original_line.amount_with_tax_l1) == (D(300), D(39), D(339))
    assert (blue.certification_status_l3 == "certified") is deductible
    assert (blue.certification_date_l3 is not None) is deductible
    assert not is_period_closed(db, aid, DAY)
    assert not is_period_closed(db, aid, date(2026, 6, 15))
    assert db.query(VATDeclaration.id).filter(
        VATDeclaration.account_id == aid, VATDeclaration.period_start <= DAY,
        VATDeclaration.period_end >= DAY).count() == 0
    voucher = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, aid), source_type="purchase_order",
        source_id=order_id, state="posted", is_reversal=False).one()
    amounts = _move_amounts(db, voucher)
    assert amounts[ACCOUNTS_PAYABLE] == (D(0), D(339))
    assert amounts[INVENTORY_GOODS] == ((D(300), D(0)) if deductible else (D(339), D(0)))
    assert amounts.get(VAT_INPUT, (D(0), D(0))) == ((D(39), D(0)) if deductible else (D(0), D(0)))
    return blue, order_id, pid


def _put(client, identity, payload, scope=None):
    return client.put(f"/api/invoices/{identity}", headers=scope or _headers(), json=payload)


def _status(response, label):
    body = response.json()
    data = body.get("data") or {}
    result = {"label": label, "http": response.status_code,
              "code": body.get("error", {}).get("code"), "review_status": data.get("review_status"),
              "review_reason": data.get("review_reason")}
    return result


def _correct_payload(items):
    return {"change_type": "return", "change_date": DAY.isoformat(),
            "amount_without_tax": "-100.00", "tax_amount": "-13.00",
            "amount_with_tax": "-113.00", "items": items,
            "review_status": "confirmed", "review_reason": "合成人工核对完整原票、税额及实际退货原件"}


def test_certified_review_requires_explicit_origin_and_returns_same_receipt(client, db):
    blue, order_id, pid = _setup(client, db, deductible=True)
    blue_id = blue.id
    a = _scope(client)
    b = _another_book(client, a, "cert-red-review")
    items = _red_items(blue, [(0, 1, "-100.00", "-13.00", "-113.00")])
    baseline = _financial(db)
    created = _post_red(client, blue, items, review_status="confirmed",
                        review_reason="合成明确要求复核通过，保留实际原票行")
    created_result = _status(created, "create complete red + confirmed requested")
    assert created.status_code == 200, created.text
    red_id = created.json()["data"]["id"]
    exact_reason = "原进项发票已认证/抵扣，红冲前需核对税务状态"
    state = _assert_red_state(client, db, red_id, blue_id, expected="pending", reason=exact_reason)
    assert state["can_edit"] is True
    assert state["items"][0]["original_invoice_item_id"] == items[0]["original_invoice_item_id"]
    assert D(str(state["items"][0]["amount_with_tax"])) == D(-113)
    assert _financial(db) == baseline

    foreign = _put(client, red_id, _correct_payload(items), scope=b)
    foreign_result = _status(foreign, "other book review")
    assert foreign.status_code == 404 and foreign_result["code"] == "INVOICE_NOT_FOUND", foreign.text
    assert _financial(db) == baseline

    before_rejected = _business_rows(db)
    for basis in (None, "", "   "):
        denied = _put(client, red_id, {"review_status": "confirmed", "review_reason": basis})
        assert denied.status_code == 409 and denied.json()["error"]["code"] == "RED_INVOICE_REVIEW_REQUIRED", denied.text
        assert _business_rows(db) == before_rejected

    reviewed = _put(client, red_id, _correct_payload(items))
    reviewed_result = _status(reviewed, "exact full-row update + confirmed requested")
    _assert_red_state(client, db, red_id, blue_id, expected="pending", reason=exact_reason)
    assert _financial(db) == baseline

    before_rejected = _business_rows(db)
    too_large = _red_items(db.get(models.Invoice, blue_id), [(0, 4, "-400", "-52", "-452")])
    excess = _put(client, red_id, {**_correct_payload(too_large), "amount_without_tax": "-400",
                                  "tax_amount": "-52", "amount_with_tax": "-452"})
    exceeds_result = _status(excess, "confirmed with amount/quantity above original")
    assert excess.status_code == 409 and exceeds_result["code"] == "RED_INVOICE_EXCEEDS_ORIGINAL", excess.text
    assert _business_rows(db) == before_rejected

    reverse = _reverse(client, blue_id, red_id)
    reversed_result = _status(reverse, "formal reverse")
    assert reverse.status_code == 409 and reversed_result["code"] == "RED_INVOICE_REVIEW_REQUIRED", reverse.text
    assert _business_rows(db) == before_rejected
    assert _financial(db) == baseline
    original = db.get(models.Invoice, blue_id)
    assert original.certification_status_l3 == "certified" and not original.is_reversed
    assert db.query(models.Inventory).filter_by(account_id=get_account_id(), product_id=pid).one().quantity_l4 == 3
    assert db.get(models.PurchaseOrder, order_id).total_price_l1 == D(339)
    assert created_result["review_status"] == reviewed_result["review_status"] == "pending"
    assert reviewed.status_code == 200
    baseline_before_review = _financial(db)
    basis = "合成原认证凭证与未申报的实际退货进项税核对"
    payload = {"review_status": "confirmed", "review_reason": basis}
    completed = _put(client, red_id, payload)
    assert completed.status_code == 200, completed.text
    reviewed_state = _assert_red_state(client, db, red_id, blue_id, expected="confirmed", reason=basis)
    assert reviewed_state["can_edit"] is False
    assert _financial(db) == baseline_before_review
    audit = db.query(models.OperationLog).filter_by(account_id=get_account_id(),entity_type="invoice",
                                                    entity_id=red_id,operation="update").all()
    proofs = [row.business_source for row in audit if row.business_source
              and row.business_source.get("kind")=="certified_red_review"]
    proof, = proofs
    assert proof["basis"] == basis and proof["original_invoice_id"] == blue_id and proof["red_invoice_id"] == red_id
    assert proof["reviewer_user_id"] and len(proof["fingerprint"]) == 64 and proof["ledger_uid"]
    approved_rows = _business_rows(db)
    approved_log_count = len(audit)
    repeated = _put(client, red_id, payload)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["data"]["id"] == red_id
    assert _business_rows(db) == approved_rows
    assert db.query(models.OperationLog).filter_by(account_id=get_account_id(),entity_type="invoice",
                                                  entity_id=red_id,operation="update").count() == approved_log_count
    changed = _put(client, red_id, {"review_status":"confirmed","review_reason":"另一依据不能覆盖原审核"})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "RED_INVOICE_REVIEW_REQUIRED", changed.text
    edit = _put(client, red_id, {"amount_with_tax":"-114.00"})
    assert edit.status_code == 409 and edit.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED", edit.text
    assert _business_rows(db) == approved_rows

    posted = _reverse(client, blue_id, red_id)
    assert posted.status_code == 200, posted.text
    db.expire_all()
    redrow = db.get(models.Invoice, red_id)
    assert redrow.booked_date_l1 == DAY
    assert db.query(models.Inventory).filter_by(account_id=get_account_id(), product_id=pid).one().quantity_l4 == 2
    voucher = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db,get_account_id()),
        source_type="invoice",source_id=red_id,state="posted",is_reversal=False).one()
    assert _move_amounts(db,voucher) == {ACCOUNTS_PAYABLE:(D(113),D(0)),INVENTORY_GOODS:(D(0),D(100)),VAT_INPUT:(D(0),D(13))}
    actual_rows = _business_rows(db)
    posted_again = _reverse(client, blue_id, red_id)
    assert posted_again.status_code == 200, posted_again.text
    assert _business_rows(db) == actual_rows


def test_certified_review_wrong_stored_amount_and_closed_period_fail_without_writes(client, db):
    blue, _, _ = _setup(client, db, deductible=True)
    blue_id = blue.id
    # Gross matches original but tax/net don't: review must use actual allocation.
    wrong = _red_items(blue, [(0, 1, "-101.00", "-12.00", "-113.00")])
    made = _post_red(client, blue, wrong)
    assert made.status_code == 200, made.text
    rid = made.json()["data"]["id"]
    _assert_red_state(client, db, rid, blue_id, expected="pending")
    payload = {"review_status":"confirmed","review_reason":"实际核对认证及原票税额"}
    old = _business_rows(db)
    denied = _put(client, rid, payload)
    assert denied.status_code == 409 and denied.json()["error"]["code"]=="RED_INVOICE_REVIEW_REQUIRED", denied.text
    assert _business_rows(db) == old
    exact = _red_items(db.get(models.Invoice,blue_id), [(0, 1, "-100.00", "-13.00", "-113.00")])
    # User-provided independent pending reason is also retained, never silently
    # replaced by a tax approval even when the underlying line is now correct.
    other_reason = "合成另有待核原件"
    corrected = _put(client,rid,{**_correct_payload(exact),"review_status":"pending","review_reason":other_reason})
    assert corrected.status_code == 200, corrected.text
    state = _assert_red_state(client, db, rid, blue_id, expected="pending")
    assert other_reason in state["review_reason"]
    old = _business_rows(db)
    blocked = _put(client,rid,payload)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"]=="RED_INVOICE_REVIEW_REQUIRED", blocked.text
    assert _business_rows(db) == old
    corrected = _put(client,rid,_correct_payload(exact))
    assert corrected.status_code == 200, corrected.text
    _assert_red_state(client, db, rid, blue_id, expected="pending")
    closed = client.post("/api/finance/month-close",headers=_headers(),
                         json={"period":"2026-06","require_confirm":False})
    assert closed.status_code == 200, closed.text
    assert is_period_closed(db,get_account_id(),DAY)
    old = _business_rows(db)
    denied = _put(client,rid,payload)
    assert denied.status_code == 409 and denied.json()["error"]["code"]=="PERIOD_CLOSED", denied.text
    assert _business_rows(db) == old


def test_uncertified_pending_line_mismatch_has_real_review_correction_and_reversal_path(client, db):
    blue, order_id, pid = _setup(client, db, deductible=False)
    blue_id = blue.id
    wrong = _red_items(blue, [(0, 1, "-90.00", "-13.00", "-103.00")])
    correct = _red_items(blue, [(0, 1, "-100.00", "-13.00", "-113.00")])
    baseline = _financial(db)
    red = _post_red(client, blue, wrong)
    _status(red, "uncertified line mismatch registration")
    assert red.status_code == 200, red.text
    rid = red.json()["data"]["id"]
    state = _assert_red_state(client, db, rid, blue_id, expected="pending")
    assert "差异待核" in state["review_reason"] and "认证" not in state["review_reason"]
    assert _financial(db) == baseline
    rejected = _reverse(client, blue_id, rid)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "RED_INVOICE_REVIEW_REQUIRED"
    assert _financial(db) == baseline

    corrected = _put(client, rid, _correct_payload(correct))
    _status(corrected, "uncertified corrected real line")
    assert corrected.status_code == 200, corrected.text
    _assert_red_state(client, db, rid, blue_id, expected="confirmed", reason="")
    assert _financial(db) == baseline

    reversed_ = _reverse(client, blue_id, rid)
    _status(reversed_, "uncertified formal reverse")
    assert reversed_.status_code == 200, reversed_.text
    db.expire_all()
    assert db.get(models.Invoice, rid).booked_date_l1 == DAY
    voucher = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, get_account_id()),
        source_type="invoice", source_id=rid, move_type="purchase_return", state="posted").one()
    amounts = _move_amounts(db, voucher)
    assert amounts[ACCOUNTS_PAYABLE] == (D(113), D(0))
    assert amounts[INVENTORY_GOODS] == (D(0), D(113))
    assert amounts.get(VAT_INPUT, (D(0), D(0))) == (D(0), D(0))
    assert db.query(models.Inventory).filter_by(account_id=get_account_id(), product_id=pid).one().quantity_l4 == 2


def test_certified_purchase_allowance_cannot_use_manual_review_to_bypass_hard_gate(client, db):
    blue, _, _ = _setup(client, db, deductible=True)
    blue_id = blue.id
    # Even a tax-only adjustment is not a proven actual return/correction
    # allocation. Ordinary net purchase allowance independently remains pending.
    for net,tax,gross in (("0","-13","-13"),("-10","-1.30","-11.30")):
        items = _red_items(db.get(models.Invoice,blue_id), [(0,0,net,tax,gross)])
        created = _post_red(client, db.get(models.Invoice,blue_id), items, change_type="allowance")
        assert created.status_code == 200, created.text
        rid = created.json()["data"]["id"]
        _assert_red_state(client,db,rid,blue_id,expected="pending")
        before = _business_rows(db)
        review = _put(client,rid,{"review_status":"confirmed","review_reason":"合成原已认证进项折让证据"})
        assert review.status_code == 409 and review.json()["error"]["code"]=="RED_INVOICE_REVIEW_REQUIRED", review.text
        _assert_red_state(client,db,rid,blue_id,expected="pending")
        reversal = _reverse(client,blue_id,rid)
        assert reversal.status_code==409 and reversal.json()["error"]["code"]=="RED_INVOICE_REVIEW_REQUIRED", reversal.text
        assert _business_rows(db)==before
