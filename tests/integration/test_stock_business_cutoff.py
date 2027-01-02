"""Actual user HTTP stock chronology and independent period-end invariant."""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.factories import api_create_product, api_create_supplier, api_create_customer
from tests.helpers import make_headers, get_account_id
from tests.integration.test_independent_reconciliation_475 import _no_invoice_purchase
from tests.integration.test_purchase_invoice_linked_advance_result import _physical


def _documents(db):
    """Every actual stock/order/voucher/period/funds table; refusal audit may remain."""
    db.rollback()
    db.expire_all()
    names = {
        "stock_moves", "inventory", "sale_orders", "sale_items", "purchase_orders",
        "purchase_items", "invoices", "invoice_items", "account_moves",
        "account_move_lines", "ledger_account_balances", "account_periods",
        "bank_transactions", "receipts", "payments", "return_allocations",
    }
    return {name: rows for name, rows in _physical(db.get_bind()) if name in names}


@pytest.fixture
def stock_case(client, db):
    aid = get_account_id()
    h = make_headers(account_id=aid, operator="user")
    pid, _ = api_create_product(client, h, name="合成时点库存商品", initial_stock=0)
    sid, _ = api_create_supplier(client, h)
    cid, _ = api_create_customer(client, h)
    return aid, h, pid, sid, cid


def _sale(client, case, day, key):
    _, h, pid, _, cid = case
    return client.post("/api/sales/no-invoice", headers=h, json={
        "business_date": day, "customer_id": cid, "payment_status": "unpaid",
        "evidence": "虚构实际销售回单", "idempotency_key": key,
        "items": [{"product_id": pid, "quantity": 1, "gross_unit_price": "101.00"}],
    })


def _buy(client, case, day, quantity, price):
    _, _, pid, sid, _ = case
    return _no_invoice_purchase(client, sid, pid, quantity, price, date_str=day)


def _assert_inventory(db, case, qty, value, *, cutoff=None):
    aid, _, pid, _, _ = case
    db.expire_all()
    if cutoff is None:
        inv = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
        assert (inv.quantity_l4, inv.total_value_l4) == (qty, Decimal(value))
    else:
        moves = db.query(models.StockMove).filter_by(account_id=aid, product_id=pid).all()
        old = [m for m in moves if m.move_date_l1.date() <= cutoff]
        # Independent direct assertions of stored signed quantity and recorded cost.
        assert sum(m.quantity_l1 for m in old) == qty
        assert sum(abs(m.total_cost_l2) * (1 if m.quantity_l1 > 0 else -1)
                   for m in old) == Decimal(value)


def _assert_sale_cost(db, case, result, day, value):
    aid, _, pid, _, _ = case
    assert result.status_code == 200, result.text
    sid = result.json()["data"]["sale_id"]
    db.expire_all()
    stock = db.query(models.StockMove).filter_by(
        account_id=aid, product_id=pid, source_type="sale_order", source_id=sid).one()
    assert (stock.quantity_l1, stock.total_cost_l2, stock.move_date_l1.date()) == (-1, Decimal(value), day)
    move = db.query(AccountMove).filter_by(
        source_type="sale_order", source_id=sid, is_reversal=False, state="posted").one()
    assert move.date_l1 == day
    lines = [(la.code, ln.debit_l2-ln.credit_l2) for ln, la in db.query(AccountMoveLine, LedgerAccount)
             .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
             .filter(AccountMoveLine.move_id == move.id).all() if la.code in ("1403", "1405")]
    assert lines == [("1405", -Decimal(value))]
    return sid, stock, move


def test_backdated_sale_cannot_borrow_future_quantity(client, db, stock_case):
    _buy(client, stock_case, "2026-06-01", 2, "50")
    before = _documents(db)
    denied = _sale(client, stock_case, "2026-05-20", "old-sale")
    assert denied.status_code == 422, denied.text
    assert "INVENTORY_COST_BASIS_INVALID" in denied.text
    assert "后来入库" in denied.text and "2026-05-20" in denied.text
    assert _documents(db) == before
    ordinary = _sale(client, stock_case, "2026-06-02", "valid-sale")
    _assert_sale_cost(db, stock_case, ordinary, date(2026, 6, 2), "50")
    _assert_inventory(db, stock_case, 1, "50")


def test_backdated_sale_uses_dated_cost_and_rebuilds_current_average_after_fixed_receipt(client, db, stock_case):
    aid, _, pid, _, _ = stock_case
    _buy(client, stock_case, "2026-05-01", 2, "50")
    _buy(client, stock_case, "2026-06-01", 2, "100")
    _, stock, _ = _assert_sale_cost(
        db, stock_case, _sale(client, stock_case, "2026-05-20", "historical-sale"),
        date(2026, 5, 20), "50")
    assert stock.cost_basis_json["rule"] == "dated_outbound"
    assert Decimal(stock.cost_basis_json["dated_average_cost"]) == Decimal("50")
    _assert_inventory(db, stock_case, 1, "50", cutoff=date(2026, 5, 31))
    _assert_inventory(db, stock_case, 3, "250")
    inv = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert inv.average_cost_l4 == Decimal("83.333333")
    _assert_sale_cost(db, stock_case, _sale(client, stock_case, "2026-06-02", "new-sale"),
                      date(2026, 6, 2), "83.33")
    _assert_inventory(db, stock_case, 2, "166.67")


def test_backdated_last_dated_unit_keeps_future_stock_and_rounding_separate(client, db, stock_case):
    _buy(client, stock_case, "2026-05-01", 1, "5.01")
    _buy(client, stock_case, "2026-06-01", 2, "10.00")
    _assert_sale_cost(db, stock_case, _sale(client, stock_case, "2026-05-20", "dated-last"),
                      date(2026, 5, 20), "5.01")
    _assert_inventory(db, stock_case, 0, "0", cutoff=date(2026, 5, 31))
    _assert_inventory(db, stock_case, 2, "20")
    final_sale = _sale(client, stock_case, "2026-06-02", "future-last")
    assert final_sale.status_code == 200, final_sale.text
    _assert_sale_cost(db, stock_case, final_sale, date(2026, 6, 2), "10")
    _assert_inventory(db, stock_case, 1, "10")


def test_safe_backdated_sale_when_later_fixed_cost_receipt_does_not_change_pool(client, db, stock_case):
    _buy(client, stock_case, "2026-05-01", 2, "50")
    _buy(client, stock_case, "2026-06-01", 2, "50")
    result = _sale(client, stock_case, "2026-05-20", "safe-old-sale")
    _assert_sale_cost(db, stock_case, result, date(2026, 5, 20), "50")
    _assert_inventory(db, stock_case, 1, "50", cutoff=date(2026, 5, 31))
    _assert_inventory(db, stock_case, 3, "150")
    final_sale = _sale(client, stock_case, "2026-06-02", "new-sale")
    assert final_sale.status_code == 200, final_sale.text
    _assert_sale_cost(db, stock_case, final_sale, date(2026, 6, 2), "50")
    _assert_inventory(db, stock_case, 2, "100")


def test_backdated_outbound_cannot_assume_a_later_outbound_cost_chain(client, db, stock_case):
    _buy(client, stock_case, "2026-05-01", 4, "50")
    _assert_sale_cost(db, stock_case, _sale(client, stock_case, "2026-06-02", "later-sale"),
                      date(2026, 6, 2), "50")
    before = _documents(db)
    rejected = _sale(client, stock_case, "2026-05-20", "earlier-sale")
    assert rejected.status_code == 422, rejected.text
    assert "INVENTORY_COST_BASIS_INVALID" in rejected.text and "已记成本" in rejected.text
    assert _documents(db) == before



def _dated_purchase(client, case, day, key, quantity, unit_price):
    _, h, pid, sid, _ = case
    return client.post("/api/purchases/no-invoice", headers=h, json={
        "supplier_id": sid, "business_date": day,
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": pid, "quantity": quantity, "unit_price": unit_price}],
        "idempotency_key": key,
    })


def test_backdated_purchase_cannot_change_later_locked_sale_cost(client, db, stock_case):
    from test_support.auth import TEST_ADMIN_USERNAME

    aid, _, _, supplier_id, _ = stock_case
    _buy(client, stock_case, "2026-05-01", 2, "50")
    sale = _sale(client, stock_case, "2026-06-02", "already-costed")
    _assert_sale_cost(db, stock_case, sale, date(2026, 6, 2), "50")
    _assert_inventory(db, stock_case, 1, "50")

    # If admitted, this purchase would move the historical weighted average at
    # the already posted sale from 50 to 75; the original COGS must not be
    # silently rewritten, and a newly admitted historical inconsistency is not
    # a valid correction.
    db.rollback()
    before = dict(_physical(db.get_bind()))
    result = _dated_purchase(client, stock_case, "2026-05-20", "retro-inbound", 2, "100")
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "INVENTORY_COST_BASIS_INVALID", result.text
    assert "2026-05-20" in result.text and "已记成本" in result.text, result.text
    db.rollback()
    db.expire_all()
    after = dict(_physical(db.get_bind()))
    # The rejection audit is deliberately outside the rolled-back business
    # transaction. Verify that sole new row precisely rather than hiding logs.
    before_logs, after_logs = before.pop("operation_logs"), after.pop("operation_logs")
    assert after == before
    new_logs = set(after_logs) - set(before_logs)
    assert set(before_logs) <= set(after_logs) and len(new_logs) == 1
    log = dict(zip((column.key for column in models.OperationLog.__table__.columns),
                   next(iter(new_logs)), strict=True))
    assert (log["account_id"], log["operation"], log["entity_type"], log["entity_id"], log["operator"]) == (
        aid, "failed", "purchase_order", 0, TEST_ADMIN_USERNAME)
    # SQLite's raw JSON column stores JSON null as the literal text "null".
    assert log["business_source"] == "null" and log["created_at"] is not None
    assert "INVENTORY_COST_BASIS_INVALID" in log["detail"] and "retro-inbound" in log["detail"]
    assert f"供应商 #{supplier_id}" in log["detail"]
    _assert_sale_cost(db, stock_case, sale, date(2026, 6, 2), "50")
    _assert_inventory(db, stock_case, 1, "50")


def test_backdated_purchase_with_only_later_fixed_receipt_keeps_amounts_and_next_cost(client, db, stock_case):
    aid, _, pid, _, _ = stock_case
    first_id = _buy(client, stock_case, "2026-05-01", 2, "50")
    later_id = _buy(client, stock_case, "2026-06-01", 2, "100")
    # Older and later fixed-price documents are already posted. Read actual
    # stored originals separately, including voucher lines, before insertion.
    def originals():
        db.expire_all()
        moves = db.query(models.StockMove).filter(
            models.StockMove.account_id == aid, models.StockMove.product_id == pid,
            models.StockMove.source_type == "purchase_order",
            models.StockMove.source_id.in_((first_id, later_id)),
        ).order_by(models.StockMove.id).all()
        assert len(moves) == 2
        vouchers = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id.in_((first_id, later_id)),
            AccountMove.is_reversal.is_(False), AccountMove.state == "posted",
        ).order_by(AccountMove.id).all()
        assert len(vouchers) == 2
        ids = [move.id for move in vouchers]
        lines = db.query(AccountMoveLine).filter(AccountMoveLine.move_id.in_(ids)).order_by(AccountMoveLine.id).all()
        return tuple(tuple(getattr(row, column.key) for column in row.__table__.columns)
                     for row in [*moves, *vouchers, *lines])

    before = originals()
    result = _dated_purchase(client, stock_case, "2026-05-20", "safe-retro-inbound", 2, "70")
    assert result.status_code == 200, result.text
    inserted_id = result.json()["data"]["purchase_id"]
    assert inserted_id not in (first_id, later_id)
    assert originals() == before
    inserted = db.query(models.StockMove).filter_by(
        account_id=aid, product_id=pid, source_type="purchase_order", source_id=inserted_id).one()
    assert (inserted.quantity_l1, inserted.total_cost_l2, inserted.move_date_l1.date()) == (
        2, Decimal("140"), date(2026, 5, 20))
    _assert_inventory(db, stock_case, 4, "240", cutoff=date(2026, 5, 31))
    _assert_inventory(db, stock_case, 6, "440")
    assert db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one().average_cost_l4 == Decimal("73.333333")
    _assert_sale_cost(db, stock_case, _sale(client, stock_case, "2026-06-02", "sale-after-safe-retro"),
                      date(2026, 6, 2), "73.33")
    _assert_inventory(db, stock_case, 5, "366.67")


def test_absolute_stocktake_cannot_use_later_quantities(client, db, stock_case):
    _, h, pid, _, _ = stock_case
    _buy(client, stock_case, "2026-06-01", 2, "50")
    before = _documents(db)
    denied = client.put(f"/api/inventory/{pid}", headers=h, json={
        "quantity": 1, "reason": "合成历史盘点", "adjust_date": "2026-05-20",
        "approved": False, "idempotency_key": "old-absolute-count",
    })
    assert denied.status_code == 422, denied.text
    assert "INVENTORY_COST_BASIS_INVALID" in denied.text and "盘点日期" in denied.text
    assert _documents(db) == before


def test_historical_negative_stock_is_visible_even_after_later_inbound(client, db, stock_case):
    _, h, _, _, _ = stock_case
    _buy(client, stock_case, "2026-06-01", 2, "50")
    result = _sale(client, stock_case, "2026-06-02", "original-valid-sale")
    sid, move, voucher = _assert_sale_cost(db, stock_case, result, date(2026, 6, 2), "50")
    def anomalies(day):
        response = client.get("/api/accounting/independent-reconciliation", headers=h,
                              params={"as_of": day})
        assert response.status_code == 200, response.text
        return [row for row in response.json()["items"] if row["category"] == "inventory_temporal_balance"]
    assert anomalies("2026-06-30") == []
    # The only changed facts in a SEPARATE, formally constrained historical
    # copy reproduce the original known bad business day. Never mutate the old
    # source or use an application write bypass.
    original_engine = db.get_bind()
    original = _physical(original_engine)
    old_day = datetime(2026, 5, 31)
    db.load_history((db.get(models.SaleOrder, sid), {"sale_date_l1": old_day}),
                    (move, {"move_date_l1": old_day}),
                    (voucher, {"date_l1": old_day.date()}))
    assert db.get_bind() is not original_engine
    assert _physical(original_engine) == original
    assert client._provider_headers(h).get("Authorization")
    for cutoff in ("2026-05-31", "2026-06-30"):
        row, = anomalies(cutoff)
        assert (row["earliest_date"], row["status"], row["actual_value"], row["evidence_identity"]) == (
            "2026-05-31", "difference", "-1", "self_evident")
    _assert_inventory(db, stock_case, 1, "50")
    preview = client.get("/api/finance/month-close/preview", headers=h,
                         params={"period": "2026-05"})
    assert preview.status_code == 200, preview.text
    assert preview.json()["can_close"] is False
    assert preview.json()["blockers"]
    before = _documents(db)
    close = client.post("/api/finance/month-close", headers=h,
                        json={"period": "2026-05", "require_confirm": True})
    assert close.status_code == 422, close.text
    assert _documents(db) == before
    assert _physical(original_engine) == original
