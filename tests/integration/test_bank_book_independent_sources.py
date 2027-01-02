"""Synthetic HTTP bank accounting: separate bank and ledger truth, not bank-statement self-proof."""
from decimal import Decimal

import pytest

from helpers import get_entity_id, make_headers
from models import BankTransaction, OpeningBalance, OpeningBalanceBankAllocation
from models_finance import AccountMove
from tests.integration.test_bank_source_convergence import _snap
from tests.integration.test_purchase_invoice_linked_advance_result import _physical

pytestmark = pytest.mark.integration
H = make_headers(account_id=1, operator="user")


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _post(client, path, body):
    resp = client.post('/api' + path, json=body, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bank(client, label):
    return get_entity_id(_post(client, "/bank-accounts", {"balance": 0, "bank_name": "虚构银行-" + label,
                                                          "account_number": "fake-" + label}))


def _entry(client, bank_id, amount, day):
    return get_entity_id(_post(client, "/bank/entry", {"entry_type": "interest_income", "amount": amount,
                                                       "transaction_date": day, "bank_account_id": bank_id,
                                                       "description": "合成利息原始流水"}))


def _read(client, day):
    result = client.get("/api/accounting/independent-reconciliation", params={"as_of": day}, headers=H)
    assert result.status_code == 200, result.text
    payload = result.json()
    return payload, payload["sections"]["funds_counterparties"]["bank_book_evidence"]


def _rows(checked):
    return {row["bank_account_id"]: row for row in checked["accounts"]}


def test_real_two_bank_entries_stay_in_their_own_book_and_cutoff(client, db):
    a, b = _bank(client, "A"), _bank(client, "B")
    tx_a = _entry(client, a, 100, "2026-07-01")
    tx_b = _entry(client, b, 200, "2026-08-01")
    from services.bank_voucher_source import resolve_bank_voucher_owners
    moves = db.query(AccountMove).filter_by(source_type="bank_entry", is_reversal=False).all()
    owners = resolve_bank_voucher_owners(db, 1, moves, None)
    assert {(int(fact["source_ref"]["source_id"]), fact["bank_account_id"], fact["status"])
            for fact in owners.values()} == {(tx_a, a, "known"), (tx_b, b, "known")}
    _, july = _read(client, "2026-07-31")
    _, august = _read(client, "2026-08-31")
    rj, ra = _rows(july), _rows(august)
    assert [(rj[k]["expected"], rj[k]["actual"]) for k in [a, b]] == [("100.00", "100.00"), ("0.00", "0.00")]
    assert [(ra[k]["expected"], ra[k]["actual"]) for k in [a, b]] == [("100.00", "100.00"), ("200.00", "200.00")]
    assert july["total"]["actual"] == "100.00"
    assert august["total"]["expected"] == august["total"]["actual"] == "300.00"
    assert all(row["movement"]["outcome"] == "matched" for row in ra.values())


def test_equal_total_does_not_hide_two_actual_bank_amount_differences(client, db):
    a, b = _bank(client, "A"), _bank(client, "B")
    tx_a, tx_b = _entry(client, a, 100, "2026-07-01"), _entry(client, b, 200, "2026-07-02")
    # Deliberate old synthetic corruption: only the raw source amounts differ,
    # actual posted 1002 journal entries remain unchanged. No new real data.
    db.load_history((db.get(BankTransaction, tx_a), {"amount_l1": Decimal("120")}),
                    (db.get(BankTransaction, tx_b), {"amount_l1": Decimal("180")}))
    payload, checked = _read(client, "2026-07-31")
    assert checked["total"]["actual"] == checked["total"]["expected"] == "300.00"
    rows = _rows(checked)
    assert [(rows[k]["movement"]["expected"], rows[k]["movement"]["actual"], rows[k]["movement"]["outcome"])
            for k in [a, b]] == [("120.00", "100.00", "difference"), ("180.00", "200.00", "difference")]
    differences = [r for r in payload["items"] if r["category"] == "bank_account_book_movement"]
    assert {r["source_document"]["id"]: r["difference_amount"] for r in differences} == {a: "20.00", b: "20.00"}
    total_row, = [r for r in payload["object_results"] if r["category"] == "gl_bank_balance"]
    assert total_row["outcome"] == "uncovered"
    assert not any(r["category"] == "gl_bank_balance" for r in payload["items"])


def test_unallocated_old_opening_is_not_silently_assigned_to_first_bank(client, db):
    a, b = _bank(client, "A"), _bank(client, "B")
    body = dict.fromkeys(("cash_balance", "accounts_receivable", "inventory_value", "fixed_assets_original",
                          "accumulated_depreciation", "intangible_assets_original", "accumulated_amortization",
                          "accounts_payable", "tax_payable", "long_term_borrowings", "retained_earnings"), 0)
    body.update(date="2026-01-01", bank_balance="100", paid_in_capital="100", force=False)
    # The live write must reject missing source. No financial or source facts move.
    before = _snap(db)
    denied = client.post("/api/opening-balances", json=body, headers=H)
    assert denied.status_code == 422, denied.text
    error = denied.json()["error"]
    assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING"
    assert error["data"]["field"] == "bank_items"
    assert _snap(db) == before

    # Create the real opening voucher with independently stated allocation, then a
    # real later bank entry. A historical copy lacks the old allocation fact only.
    opening_id = get_entity_id(_post(client, "/opening-balances", {
        **body, "bank_items": [{"bank_account_id": a, "amount": "100"}],
    }))
    _entry(client, b, 200, "2026-07-01")
    _, complete = _read(client, "2026-07-31")
    actual = _rows(complete)
    assert (actual[a]["expected"], actual[a]["actual"]) == ("100.00", "100.00")
    assert (actual[b]["expected"], actual[b]["actual"]) == ("200.00", "200.00")
    assert complete["total"]["expected"] == complete["total"]["actual"] == "300.00"
    opening = db.get(OpeningBalance, opening_id)
    allocation = db.query(OpeningBalanceBankAllocation).filter_by(opening_balance_id=opening_id).one()
    assert opening.bank_allocation_status == "allocated"
    assert allocation.bank_account_id == a and allocation.amount_l1 == Decimal("100")
    original_engine = db.get_bind()
    original_rows = _physical(original_engine)
    db.load_history((opening, {"bank_allocation_status": None}), (allocation, None))
    assert db.get_bind() is not original_engine
    assert _physical(original_engine) == original_rows
    assert db.get(OpeningBalance, opening_id).bank_allocation_status is None
    assert db.query(OpeningBalanceBankAllocation).filter_by(opening_balance_id=opening_id).count() == 0
    _, checked = _read(client, "2026-07-31")
    assert checked["total"]["expected"] == checked["total"]["actual"] == "300.00"
    rows = _rows(checked)
    assert all(rows[k]["outcome"] == "uncovered" and rows[k]["expected"] is None and rows[k]["actual"] is None for k in (a, b))
    assert rows[a]["movement"]["expected"] == rows[a]["movement"]["actual"] == "0.00"
    assert rows[b]["movement"]["expected"] == rows[b]["movement"]["actual"] == "200.00"
    assert any(row["source_type"] == "opening_balance" and row["bank_account_id"] is None
               for row in checked["unassigned_sources"])
    assert checked["status"] == "needs_review"
    assert _physical(original_engine) == original_rows


def test_real_book_net_signs_with_fee_and_reversal(client, db):
    """A debit and a credit in the same bank must net, not become both positive."""
    a = _bank(client, "signed")
    deposit_id = _entry(client, a, 100, "2026-07-01")
    fee_id = get_entity_id(_post(client, "/bank/entry", {
        "entry_type": "bank_fee", "amount": 37, "transaction_date": "2026-07-02",
        "bank_account_id": a, "description": "合成手续费原始流水",
    }))
    assert fee_id != deposit_id
    _, checked = _read(client, "2026-07-31")
    row = _rows(checked)[a]
    assert (row["expected"], row["actual"], checked["total"]["actual"]) == ("63.00", "63.00", "63.00")
    before = db.query(AccountMove).filter_by(
        source_type="bank_entry", source_id=fee_id, is_reversal=False, state="posted",
    ).one()
    before_id = before.id
    _post(client, f"/bank-transactions/{fee_id}/reverse", {})
    db.expire_all()
    after = db.query(AccountMove).filter_by(
        source_type="bank_entry", source_id=fee_id, is_reversal=True, state="posted",
    ).one()
    assert after.reversed_entry_id == before_id
    _, checked = _read(client, "2026-07-31")
    row = _rows(checked)[a]
    assert (row["expected"], row["actual"], checked["total"]["actual"]) == ("100.00", "100.00", "100.00")
