"""Actual sales, red allowances, order due and cancellation across domains."""
from decimal import Decimal

import pytest

import models
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_red_invoice_lines import (
    _business_rows, _post_red, _reverse, _sale_invoice,
)
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_purchase_advance_reversal_source import _call, _history
from tests.integration.test_purchase_return_source_authority import select_actual_mcp
from tests.integration.test_purchase_invoice_linked_advance_result import _physical


def _regular_sale(client, db):
    _switch_to_general(client)
    original, product = _sale_invoice(client, db, quantity=3)
    order = db.get(models.SaleOrder, original.related_order_id)
    assert order.total_price_l1 == Decimal("339.00")
    return original, product, order


def _draft_sales_allowance(client, db):
    original, product, order = _regular_sale(client, db)
    item = original.items[0]
    stock_before = db.query(models.StockMove).filter_by(product_id=product).count()
    recorded = _post_red(client, original, [{
        "product_id": product, "quantity": 0,
        "unit_price": str(item.unit_price_l1), "tax_rate": str(item.tax_rate_l1),
        "amount_without_tax": "-30.00", "tax_amount": "-3.90",
        "amount_with_tax": "-33.90", "original_invoice_item_id": item.id,
    }], change_type="allowance")
    assert recorded.status_code == 200, recorded.text
    red_id = recorded.json()["data"]["id"]
    db.expire_all()
    red = db.get(models.Invoice, red_id)
    assert red.related_original_invoice_id == original.id and red.booked_date_l1 is None
    return original, product, order, red_id, stock_before


def _posted_sales_allowance(client, db):
    original, product, order, red_id, stock_before = _draft_sales_allowance(client, db)
    posted = _reverse(client, original.id, red_id)
    assert posted.status_code == 200, posted.text
    db.expire_all()
    red = db.get(models.Invoice, red_id)
    assert red.related_original_invoice_id == original.id and red.booked_date_l1 is not None
    assert not db.get(models.Invoice, original.id).is_reversed
    assert db.query(models.StockMove).filter_by(product_id=product).count() == stock_before
    return order, red


def _receivable_lines(db, order, red):
    rows = db.query(AccountMove, AccountMoveLine).join(
        AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        LedgerAccount.code == "1122", AccountMove.state == "posted",
        AccountMove.ledger_id == get_existing_ledger_id(db, order.account_id),
        LedgerAccount.ledger_id == get_existing_ledger_id(db, order.account_id),
        AccountMoveLine.partner_id == order.customer_id,
        AccountMoveLine.partner_type == "customer",
    ).all()
    original_line = [line for move, line in rows if move.source_type == "sale_order" and move.source_id == order.id]
    adjustment_line = [line for move, line in rows if move.source_type == "invoice" and move.source_id == red.id]
    assert len(original_line) == len(adjustment_line) == 1
    assert original_line[0].debit_l2 == Decimal("339.00")
    assert adjustment_line[0].credit_l2 == Decimal("33.90")
    assert sum((line.debit_l2-line.credit_l2 for _, line in rows), Decimal(0)) == Decimal("305.10")
    return original_line[0], adjustment_line[0]


def test_booked_sale_allowance_reduces_actual_order_due_without_new_receipt(client, db, fresh_tables, monkeypatch):
    order, red = _posted_sales_allowance(client, db)
    _receivable_lines(db, order, red)
    assert db.query(models.Receipt).filter_by(account_id=order.account_id).count() == 0
    before = _business_rows(db)
    listed = client.get("/api/sales", headers=_headers(), params={
        "customer_id": order.customer_id, "include_receivable": True,
    })
    assert listed.status_code == 200, listed.text
    actual = next(item for item in listed.json()["items"] if item["id"] == order.id)
    assert Decimal(str(actual["remaining_receivable"])) == Decimal("305.10"), actual
    assert _business_rows(db) == before

    # The actual MCP SDK and reconciliation read the same original noncash
    # adjustment, not a guessed receipt or today’s current balance.
    context = select_actual_mcp(db, order.account_id, monkeypatch)
    try:
        before_mcp = _business_rows(db)
        read = _call("get_sale_order", {"order_id": order.id})
        assert read["ok"], read
        assert read["receipt_summary"] == {"net_received": 0.0, "remaining_receivable": 305.1}
        assert read["unpaid_return_balance"] == {
            "status": "verified_unpaid_return", "noncash_return_reduction": 33.9, "remaining_due": 305.1,
        }
        assert _business_rows(db) == before_mcp
        through = _call("get_sale_order", {"order_id": order.id})
        assert through == read and _business_rows(db) == before_mcp
    finally:
        context.init_default_account()

    statement = client.get("/api/reconciliations/detail", headers=_headers(), params={
        "party_type": "customer", "partner_id": order.customer_id,
        "start_date": "2026-06-15", "end_date": "2026-06-20",
    })
    assert statement.status_code == 200, statement.text
    data = statement.json()
    assert Decimal(str(data["closing_balance"])) == Decimal("305.10")
    assert Decimal(str(data["noncash_return_reduction"])) == Decimal("33.90")
    assert data["balance_status"] == "verified_unpaid_returns"
    assert _business_rows(db) == before_mcp


def test_booked_sale_allowance_blocks_full_order_cancellation(client, db, fresh_tables):
    order, red = _posted_sales_allowance(client, db)
    _receivable_lines(db, order, red)
    before = _business_rows(db)
    response = client.post(f"/api/sales/{order.id}/cancel", headers=_headers())
    assert response.status_code == 422, response.text
    payload = response.json()["error"]
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["data"]["field"] == "posted_red_adjustment"
    assert payload["data"]["red_invoice_id"] == red.id
    assert _business_rows(db) == before


def test_no_adjustment_original_sale_can_cancel_without_residual(client, db, fresh_tables):
    _, _, order = _regular_sale(client, db)
    cancelled = client.post(f"/api/sales/{order.id}/cancel", headers=_headers())
    assert cancelled.status_code == 200, cancelled.text
    db.expire_all()
    assert db.get(models.SaleOrder, order.id).status == "cancelled"
    rows = db.query(AccountMoveLine).join(AccountMove, AccountMove.id == AccountMoveLine.move_id).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        LedgerAccount.code == "1122", AccountMove.state == "posted",
        AccountMove.ledger_id == get_existing_ledger_id(db, order.account_id),
        LedgerAccount.ledger_id == get_existing_ledger_id(db, order.account_id),
        AccountMoveLine.partner_id == order.customer_id,
        AccountMoveLine.partner_type == "customer",
    ).all()
    assert len(rows) == 2
    assert sum((line.debit_l2-line.credit_l2 for line in rows), Decimal(0)) == Decimal("0.00")



def test_draft_allowance_neither_reduces_due_nor_blocks_order_cancellation(client, db, fresh_tables):
    original, _, order, red_id, _ = _draft_sales_allowance(client, db)
    before = _business_rows(db)
    listed = client.get("/api/sales", headers=_headers(), params={
        "customer_id": order.customer_id, "include_receivable": True,
    })
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == order.id)
    assert Decimal(str(row["remaining_receivable"])) == Decimal("339.00")
    assert _business_rows(db) == before
    cancelled = client.post(f"/api/sales/{order.id}/cancel", headers=_headers())
    assert cancelled.status_code == 200, cancelled.text
    db.expire_all()
    assert db.get(models.SaleOrder, order.id).status == "cancelled"
    assert db.get(models.Invoice, red_id).booked_date_l1 is None
    assert db.query(AccountMove).filter_by(source_type="invoice", source_id=red_id).count() == 0
    original_voucher = db.query(AccountMove).filter_by(
        source_type="sale_order", source_id=order.id, is_reversal=False, state="posted",
    ).one()
    assert db.query(AccountMove).filter_by(
        reversed_entry_id=original_voucher.id, is_reversal=True, state="posted",
    ).count() == 1
    assert db.get(models.Invoice, original.id).related_order_id == order.id


@pytest.mark.parametrize("source", ["red", "order"])
def test_booked_allowance_with_broken_original_voucher_stays_unknown_and_blocks_cancel(client, db, fresh_tables, source):
    order, red = _posted_sales_allowance(client, db)
    _receivable_lines(db, order, red)
    kind, identity = ("invoice", red.id) if source == "red" else ("sale_order", order.id)
    actual = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, order.account_id), source_type=kind,
        source_id=identity, state="posted", is_reversal=False,
    ).one()
    original_engine, original_rows = _history(db, (actual, {"source_id": identity + 10000}))
    before = _business_rows(db)
    listed = client.get("/api/sales", headers=_headers(), params={
        "customer_id": order.customer_id, "include_receivable": True,
    })
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == order.id)
    assert row["remaining_receivable"] is None
    blocked = client.post(f"/api/sales/{order.id}/cancel", headers=_headers())
    assert blocked.status_code == 422, blocked.text
    error = blocked.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["data"]["field"] == "posted_red_adjustment"
    assert error["data"]["red_invoice_id"] == red.id
    assert _business_rows(db) == before
    assert _physical(original_engine) == original_rows
