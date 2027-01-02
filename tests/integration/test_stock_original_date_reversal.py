"""Real original-date purchase reversal cannot borrow stock acquired later."""
from collections import Counter
from datetime import date
from decimal import Decimal

import pytest

import models
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_purchase_invoice_linked_advance_result import _physical
from tests.integration.test_stock_business_cutoff import (
    _assert_inventory, _assert_sale_cost, _buy, _sale, stock_case,  # noqa: F401
)

pytestmark = pytest.mark.integration


def _snapshot(db):
    db.rollback()
    db.expire_all()
    return _physical(db.get_bind())


def _purchase_original(db, case, purchase_id):
    account_id, _, product_id, _, _ = case
    db.expire_all()
    stock = db.query(models.StockMove).filter_by(
        account_id=account_id, product_id=product_id, source_type="purchase_order",
        source_id=purchase_id,
    ).one()
    assert (stock.quantity_l1, stock.total_cost_l2) == (2, Decimal("100"))
    move = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, account_id),
        source_type="purchase_order", source_id=purchase_id,
        is_reversal=False, state="posted",
    ).one()
    return stock, move


def _voucher_lines(db, move_id):
    return Counter(tuple(row) for row in db.query(
        LedgerAccount.code, AccountMoveLine.partner_type, AccountMoveLine.partner_id,
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
    .filter(AccountMoveLine.move_id == move_id))


def test_original_day_purchase_cancel_cannot_borrow_later_replenishment(client, db, stock_case):
    account_id, h, product_id, _, _ = stock_case
    purchase_id = _buy(client, stock_case, "2026-05-01", 2, "50")
    _, original = _purchase_original(db, stock_case, purchase_id)
    original_id = original.id
    sale = _sale(client, stock_case, "2026-06-02", "original-date-blocked-sale")
    _assert_sale_cost(db, stock_case, sale, date(2026, 6, 2), "50")
    _buy(client, stock_case, "2026-06-05", 2, "100")
    _assert_inventory(db, stock_case, 3, "250")
    _assert_inventory(db, stock_case, 1, "50", cutoff=date(2026, 6, 2))

    # Current pool can afford a 2-unit ¥100 reversal, but canceling at
    # May 1 would make June 2 stock -1 / -50 until later replenishment.
    # No explicit refund or alternate red-invoice date was requested.
    before = _snapshot(db)
    response = client.post(f"/api/purchases/{purchase_id}/cancel", headers=h)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVENTORY_COST_BASIS_INVALID"
    assert "2026-05-01" in response.text and "已记成本" in response.text
    assert _snapshot(db) == before, "All persisted business and audit rows must remain unchanged"
    assert db.get(models.PurchaseOrder, purchase_id).status == "completed"
    assert db.query(AccountMove).filter_by(reversed_entry_id=original_id).count() == 0
    assert db.query(models.StockMove).filter_by(
        account_id=account_id, product_id=product_id, source_type="purchase_order_reversal",
        source_id=purchase_id,
    ).count() == 0
    _assert_sale_cost(db, stock_case, sale, date(2026, 6, 2), "50")
    _assert_inventory(db, stock_case, 3, "250")


def test_original_day_purchase_cancel_without_later_cost_dependents_preserves_fixed_receipt(client, db, stock_case):
    account_id, h, product_id, _, _ = stock_case
    purchase_id = _buy(client, stock_case, "2026-05-01", 2, "50")
    stock, original = _purchase_original(db, stock_case, purchase_id)
    stock_id, original_id = stock.id, original.id
    original_lines = _voucher_lines(db, original_id)
    assert sum(debit for (_, _, _, debit, _) in original_lines.elements()) == Decimal("100")
    later_id = _buy(client, stock_case, "2026-06-05", 2, "100")
    later_stock = db.query(models.StockMove).filter_by(
        account_id=account_id, product_id=product_id, source_type="purchase_order", source_id=later_id,
    ).one()
    later_stock_id = later_stock.id
    # The later actual purchase is fixed-price; reversal must not change its
    # quantity, cost, date, or posted voucher/lines.
    later_doc = tuple(getattr(later_stock, c.key) for c in later_stock.__table__.columns)
    later_move = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, account_id),
        source_type="purchase_order", source_id=later_id, state="posted", is_reversal=False,
    ).one()
    later_move_id = later_move.id
    later_voucher = tuple(getattr(later_move, c.key) for c in later_move.__table__.columns)
    later_lines = _voucher_lines(db, later_move_id)
    _assert_inventory(db, stock_case, 4, "300")
    before = dict(_snapshot(db))
    response = client.post(f"/api/purchases/{purchase_id}/cancel", headers=h)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(models.PurchaseOrder, purchase_id).status == "cancelled"
    assert db.get(models.StockMove, stock_id).total_cost_l2 == Decimal("100")
    reversed_stock = db.query(models.StockMove).filter_by(
        account_id=account_id, product_id=product_id,
        source_type="purchase_order_reversal", source_id=purchase_id,
    ).one()
    assert (reversed_stock.quantity_l1, reversed_stock.total_cost_l2, reversed_stock.move_date_l1.date()) == (
        -2, Decimal("100"), date(2026, 5, 1))
    mirror = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, account_id),
        reversed_entry_id=original_id, state="posted", is_reversal=True,
    ).one()
    assert mirror.date_l1 == db.get(AccountMove, original_id).date_l1 == date(2026, 5, 1)
    assert _voucher_lines(db, mirror.id) == Counter(
        (code, partner_type, partner_id, credit, debit)
        for code, partner_type, partner_id, debit, credit in original_lines.elements())
    assert _voucher_lines(db, original_id) == original_lines
    existing = db.get(models.StockMove, later_stock_id)
    assert tuple(getattr(existing, c.key) for c in existing.__table__.columns) == later_doc
    existing_move = db.get(AccountMove, later_move_id)
    assert tuple(getattr(existing_move, c.key) for c in existing_move.__table__.columns) == later_voucher
    assert _voucher_lines(db, later_move_id) == later_lines
    _assert_inventory(db, stock_case, 0, "0", cutoff=date(2026, 5, 31))
    _assert_inventory(db, stock_case, 2, "200")
    assert db.query(models.Inventory).filter_by(
        account_id=account_id, product_id=product_id).one().average_cost_l4 == Decimal("100")
    after = dict(_snapshot(db))
    # A pure unpaid cancellation must not invent cash/repayment/return flows.
    for name in ("bank_transactions", "receipts", "payments", "personal_advances", "return_allocations"):
        assert after[name] == before[name], name
    _assert_sale_cost(db, stock_case,
                      _sale(client, stock_case, "2026-06-06", "original-date-positive-sale"),
                      date(2026, 6, 6), "100")
    _assert_inventory(db, stock_case, 1, "100")
