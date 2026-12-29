"""逐笔核验收付款凭证客商；与正确核销链接、未知期初分户分别取证。"""
from datetime import date

import pytest

from factories import (
    api_create_bank_account, api_create_customer, api_create_product, api_create_supplier,
)
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile
from test_support.reconciliation_fixtures import _h, _no_invoice_sale, _receipt
from tests.integration.test_independent_reconciliation_475 import _no_invoice_purchase, _payment
from tests.integration.test_misposting_trace_496 import _preview, _reconcile, _replay, _reverse_move
from tests.integration.test_sale_items_edit import _seed_stock
from tests.integration.test_settlement_identity import _assert_month

pytestmark = pytest.mark.integration
CATEGORY = "settlement_voucher_partner"
CAUSE = "settlement_voucher_partner_mismatch"


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _pair(client, kind, *, first_amount="50.00"):
    bank, _ = api_create_bank_account(client, _h())
    opening = client.post("/api/opening-balances", headers=_h(), json={
        "date": "2026-01-01", "cash_balance": 0, "bank_balance": 1000,
        "accounts_receivable": 1, "inventory_value": 0, "fixed_assets_original": 0,
        "accumulated_depreciation": 0, "intangible_assets_original": 0,
        "accumulated_amortization": 0, "accounts_payable": 1, "tax_payable": 0,
        "long_term_borrowings": 0, "paid_in_capital": 1000, "retained_earnings": 0,
        "force": False,
    })
    assert opening.status_code == 200, opening.text
    receipt = kind == "receipt"
    factory = api_create_customer if receipt else api_create_supplier
    partners = [factory(client, _h())[0] for _ in range(2)]
    if receipt:
        product = _seed_stock(client)
        orders = [_no_invoice_sale(client, product, 2, "101.00", customer_id=p) for p in partners]
    else:
        product, _ = api_create_product(client, _h())
        orders = [_no_invoice_purchase(client, p, product, 2, "101.00") for p in partners]
    register = _receipt if receipt else _payment
    cash = [register(client, order, bank, amount)
            for order, amount in zip(orders, [first_amount, "50.00"])]
    return partners, orders, cash


def _move_and_line(db, kind, cash_id, *, reversal=False):
    query = db.query(AccountMove).filter_by(source_type=kind, source_id=cash_id,
                                          is_reversal=reversal, state="posted")
    move = query.one()
    party = "customer" if kind == "receipt" else "supplier"
    line, = [line for line in move.line_ids if line.partner_type == party]
    return move, line


def _evidence(client, kind, day="2026-06-30"):
    result = _reconcile(client, day)
    return {row["source_id"]: row for row in result["object_results"]
            if row["category"] == CATEGORY and row["source_kind"] == kind}


@pytest.mark.parametrize("kind", ["receipt", "payment"])
@pytest.mark.parametrize("wrong", ["clean", "one", "swap", "missing", "type"])
def test_cash_voucher_party_even_when_opening_partner_unknown(client, db, kind, wrong):
    partners, orders, cash = _pair(client, kind)
    old = [_move_and_line(db, kind, cash_id)[1] for cash_id in cash]
    assert [line.partner_id for line in old] == partners
    links = db.query(AccountPartialReconcile).order_by(AccountPartialReconcile.id).all()
    assert len(links) == 2
    link_state = [(row.id, row.debit_move_id, row.credit_move_id, row.amount_l2) for row in links]
    count = 0 if wrong == "clean" else 2 if wrong == "swap" else 1
    updates = []
    for i in range(count):
        change = {"partner_id": partners[1 - i]}
        if wrong == "missing":
            change = {"partner_id": None, "partner_type": None}
        elif wrong == "type":
            change = {"partner_type": "supplier" if kind == "receipt" else "customer"}
        updates.append((old[i], change))
    if updates:
        db.load_history(*updates)
    result = _reconcile(client, "2026-06-30")
    links = db.query(AccountPartialReconcile).order_by(AccountPartialReconcile.id).all()
    assert [(row.id, row.debit_move_id, row.credit_move_id, row.amount_l2) for row in links] == link_state
    targets = [row for row in result["object_results"]
               if row["category"] == "settlement_target" and row["source_kind"] == kind]
    assert {row["source_id"]: row["outcome"] for row in targets} == {ident: "matched" for ident in cash}
    evidence = _evidence(client, kind)
    assert {ident: (row["outcome"], row["expected"], row["actual"]) for ident, row in evidence.items()} == {
        ident: ("difference", "50.00", "0.00") if ident in cash[:count] else ("matched", "50.00", "50.00")
        for ident in cash
    }
    for i, ident in enumerate(cash):
        refs = {(r["source_type"], r["source_id"]) for r in evidence[ident]["source_refs"]}
        order_kind = "sale_order" if kind == "receipt" else "purchase_order"
        party = "customer" if kind == "receipt" else "supplier"
        assert {(kind, str(ident)), (order_kind, str(orders[i])),
                (party, str(partners[i]))} <= refs
    rows = _assert_month(client, CAUSE, cash[:count], "50.00")
    assert {row["source_document"]["kind"] for row in rows} == ({kind} if count else set())


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_wrong_party_with_no_allocations_still_detected(client, db, kind):
    partners, _, cash = _pair(client, kind)
    _, line = _move_and_line(db, kind, cash[0])
    field = "credit_move_id" if kind == "receipt" else "debit_move_id"
    link = db.query(AccountPartialReconcile).filter_by(**{field: line.id}).one()
    db.delete(link)
    db.commit()
    evidence = _evidence(client, kind)
    assert evidence[cash[0]]["outcome"] == "matched"
    targets = [row for row in _reconcile(client, "2026-06-30")["object_results"]
               if row["category"] == "settlement_target" and row["source_kind"] == kind]
    assert {row["source_id"]: row["outcome"] for row in targets}[cash[0]] == "uncovered"
    db.load_history((line, {"partner_id": partners[1]}))
    assert _evidence(client, kind)[cash[0]]["outcome"] == "difference"
    _assert_month(client, CAUSE, cash[:1], "50.00")


def test_unallocated_receipt_excess_has_independent_party_evidence(client):
    _, _, cash = _pair(client, "receipt", first_amount="250.00")
    evidence = _evidence(client, "receipt")
    assert (evidence[cash[0]]["outcome"], evidence[cash[0]]["expected"],
            evidence[cash[0]]["actual"]) == ("matched", "250.00", "250.00")
    _assert_month(client, CAUSE, [], "50.00")


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_actual_mirror_reversal_neutralizes_same_wrong_historical_party(client, db, kind):
    partners, _, cash = _pair(client, kind)
    original, line = _move_and_line(db, kind, cash[0])
    db.load_history((line, {"partner_id": partners[1]}))
    assert _evidence(client, kind)[cash[0]]["outcome"] == "difference"
    endpoint = "receipts" if kind == "receipt" else "payments"
    reversed_response = client.post(f"/api/{endpoint}/{cash[0]}/reverse", headers=_h())
    assert reversed_response.status_code == 200, reversed_response.text
    db.expire_all()
    reversal = db.query(AccountMove).filter_by(reversed_entry_id=original.id,
                                             is_reversal=True, state="posted").one()
    reverse_line, = [row for row in reversal.line_ids if row.partner_type == line.partner_type]
    assert reverse_line.partner_id == partners[1]
    evidence = _evidence(client, kind)[cash[0]]
    assert (evidence["outcome"], evidence["expected"], evidence["actual"]) == ("matched", "0.00", "0.00")
    _assert_month(client, CAUSE, [], "50.00")


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_history_only_reversal_is_not_proof_of_replacement(client, db, kind):
    partners, _, cash = _pair(client, kind)
    original, line = _move_and_line(db, kind, cash[0])
    db.load_history((line, {"partner_id": partners[1]}))
    _reverse_move(db, original, date(2026, 7, 12), source_id=original.id)
    db.commit()
    june = _replay(client, "2026-06")["months"][-1]
    found, = [row for row in june["items"] if row["category"] == CATEGORY]
    assert found["source_document"]["id"] == cash[0]
    july = _replay(client, "2026-07")["months"][-1]
    pending, = [row for row in july["items"] if row["key"] == found["key"]]
    assert pending["lifecycle"] == "unreviewed"
    assert _preview(client, "2026-07")["can_close"] is False
    replacement = AccountMove(
        ledger_id=original.ledger_id, journal_id=original.journal_id,
        name=f"FIX-CASH-{original.id}", move_type="entry", date_l1=date(2026, 8, 12),
        state="draft", source_type=kind, source_id=cash[0],
        amount_total_l2=original.amount_total_l2, amount_untaxed_l2=original.amount_untaxed_l2,
        amount_tax_l2=original.amount_tax_l2, is_reversal=False,
    )
    db.add(replacement)
    db.flush()
    for old in original.line_ids:
        db.add(AccountMoveLine(
            move_id=replacement.id, ledger_account_id=old.ledger_account_id,
            debit_l2=old.debit_l2, credit_l2=old.credit_l2, name=old.name,
            partner_type=old.partner_type, partner_id=partners[0] if old.id == line.id else old.partner_id,
        ))
    db.flush()
    replacement.state = "posted"
    db.commit()
    august = _replay(client, "2026-08")["months"][-1]
    corrected, = [row for row in august["corrected_items"] if row["key"] == found["key"]]
    evidence = corrected["resolution_evidence"]
    assert evidence["basis"] == "object_evidence"
    assert evidence["expected"] == evidence["actual"] == "50.00"
    assert _evidence(client, kind, "2026-08-31")[cash[0]]["outcome"] == "matched"


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_actual_mirror_with_wrong_reversal_party_is_not_valid_correction(client, db, kind):
    partners, _, cash = _pair(client, kind)
    original, line = _move_and_line(db, kind, cash[0])
    endpoint = "receipts" if kind == "receipt" else "payments"
    reversed_response = client.post(f"/api/{endpoint}/{cash[0]}/reverse", headers=_h())
    assert reversed_response.status_code == 200, reversed_response.text
    db.expire_all()
    reversal = db.query(AccountMove).filter_by(reversed_entry_id=original.id,
                                             is_reversal=True, state="posted").one()
    reverse_line, = [row for row in reversal.line_ids if row.partner_type == line.partner_type]
    assert reverse_line.partner_id == partners[0]
    db.load_history((reverse_line, {"partner_id": partners[1]}))
    evidence = _evidence(client, kind)[cash[0]]
    assert evidence["outcome"] == "difference"
    findings = _assert_month(client, CAUSE, cash[:1], "50.00")
    assert {item["id"] for item in findings[0]["related_vouchers"]} == {original.id, reversal.id}
