"""Actual purchase cancellation/return boundaries, on isolated signed test books."""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.factories import api_create_customer, api_create_product, api_create_supplier
from tests.helpers import get_account_id, make_headers
from tests.integration.test_purchase_invoice_linked_advance_result import _physical


@pytest.fixture
def stock_case(client):
    aid = get_account_id()
    headers = make_headers(account_id=aid, operator="user")
    pid, _ = api_create_product(client, headers, initial_stock=0)
    supplier, _ = api_create_supplier(client, headers)
    customer, _ = api_create_customer(client, headers)
    return aid, headers, pid, supplier, customer


def _purchase(client, case, day, qty, price, key):
    _, h, pid, supplier, _ = case
    response = client.post("/api/purchases/no-invoice", headers=h, json={
        "supplier_id": supplier, "business_date": day, "payment_method": "company",
        "payment_status": "unpaid", "purpose": "resale", "idempotency_key": key,
        "items": [{"product_id": pid, "quantity": qty, "unit_price": price}],
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]["purchase_id"]


def _sale(client, case, day, qty):
    _, h, pid, _, customer = case
    response = client.post("/api/sales/no-invoice", headers=h, json={
        "customer_id": customer, "business_date": day, "payment_status": "unpaid",
        "evidence": "合成实际销售", "idempotency_key": "cent-boundary-sale",
        "items": [{"product_id": pid, "quantity": qty, "gross_unit_price": "2.00"}],
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]["sale_id"]


def _inventory(db, case):
    aid, _, pid, _, _ = case
    db.expire_all()
    row = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    return row.quantity_l4, row.total_value_l4, row.average_cost_l4


def _moves(db, case):
    aid, _, pid, _, _ = case
    return db.query(models.StockMove).filter_by(account_id=aid, product_id=pid).all()


def _assert_pool(db, case, qty, value):
    actual_qty, actual_value, _ = _inventory(db, case)
    assert (actual_qty, actual_value) == (qty, Decimal(value))
    moves = _moves(db, case)
    assert sum(m.quantity_l1 for m in moves) == qty
    assert sum(abs(m.total_cost_l2) * (1 if m.quantity_l1 > 0 else -1)
               if m.quantity_l1 else m.total_cost_l2 for m in moves) == Decimal(value)
    ledger_id = get_existing_ledger_id(db, case[0])
    lines = db.query(AccountMoveLine).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.ledger_id == ledger_id, AccountMove.state == "posted",
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "1405",
    ).all()
    assert sum(line.debit_l2 - line.credit_l2 for line in lines) == Decimal(value)


def _snapshot(db):
    db.rollback()
    db.expire_all()
    return dict(_physical(db.get_bind()))


@pytest.mark.parametrize("cheaper_price,pre_value,expected_after", [
    ("0.33", "0.99", None),
    ("0.333333", "1.00", "0.00"),
    ("0.34", "1.01", "0.01"),
])
def test_same_day_purchase_cancel_never_creates_negative_inventory(
        client, db, stock_case, cheaper_price, pre_value, expected_after):
    aid, headers, pid, _, _ = stock_case
    business_day = "2026-06-18"
    purchase_a = _purchase(client, stock_case, business_day, 1, "1.00", "cent-origin")
    _purchase(client, stock_case, business_day, 3, cheaper_price, "cent-other")
    sale_id = _sale(client, stock_case, business_day, 2)
    _assert_pool(db, stock_case, 2, pre_value)
    sale_move, = [m for m in _moves(db, stock_case)
                  if m.source_type == "sale_order" and m.source_id == sale_id]
    assert (sale_move.quantity_l1, sale_move.total_cost_l2) == (
        -2, Decimal("1.00") if cheaper_price != "0.34" else Decimal("1.01"))
    before = _snapshot(db)
    response = client.post(f"/api/purchases/{purchase_a}/cancel", headers=headers)
    actual = _inventory(db, stock_case)
    reverse_rows = [m for m in _moves(db, stock_case) if m.source_id == purchase_a
                    and m.source_type == "purchase_order_reversal"]
    if expected_after is None:
        assert response.status_code == 422, (
            f"同日取消状态={response.status_code}, 实际池={actual}, "
            f"实际反向流水={[(m.quantity_l1, m.total_cost_l2) for m in reverse_rows]}, {response.text}")
        assert response.json()["error"]["code"] == "INVENTORY_COST_BASIS_INVALID", response.text
        assert "负值" in response.text
        _assert_pool(db, stock_case, 2, pre_value)
        assert not reverse_rows
        assert db.query(models.PurchaseOrder).filter_by(account_id=aid, id=purchase_a).one().status == "completed"
        after = _snapshot(db)
        # Failure audit is not a business mutation; all other persistent tables remain exactly equal.
        original_logs, current_logs = before.pop("operation_logs"), after.pop("operation_logs")
        assert after == before
        assert set(original_logs) <= set(current_logs)
    else:
        assert response.status_code == 200, response.text
        assert db.query(models.PurchaseOrder).filter_by(account_id=aid, id=purchase_a).one().status == "cancelled"
        _assert_pool(db, stock_case, 1, expected_after)
        assert actual[2] == Decimal(expected_after)
        reversal, = reverse_rows
        assert (reversal.product_id, reversal.quantity_l1, reversal.total_cost_l2,
                reversal.move_date_l1.date()) == (pid, -1, Decimal("1.00"), date(2026, 6, 18))
        ledger_id = get_existing_ledger_id(db, aid)
        assert db.query(AccountMove).filter_by(
            ledger_id=ledger_id, source_type="purchase_order", source_id=purchase_a,
            is_reversal=True, state="posted").count() == 1


def test_inventory_engine_cannot_reverse_before_actual_original_date(client, db, stock_case):
    aid, _, pid, _, _ = stock_case
    _purchase(client, stock_case, "2026-05-01", 5, "50", "early-stock")
    later = _purchase(client, stock_case, "2026-06-01", 2, "50", "future-origin")
    _assert_pool(db, stock_case, 7, "350")
    before = _snapshot(db)
    # Use the real persisted origin, not a fabricated StockMove. Direct engine
    # probe only: the rejected operation must not leave any business changes.
    try:
        with pytest.raises(BusinessError) as exc:
            InventoryEngine(db).reverse(
                aid, pid, 1, Decimal("50"), "purchase_order", later,
                operator="fixture-stock", move_date=datetime(2026, 5, 20),
            )
        assert exc.value.code is ErrorCode.INVENTORY_COST_BASIS_INVALID
        assert "早于原库存流水" in exc.value.data["details"]
        _assert_pool(db, stock_case, 7, "350")
        assert not [m for m in _moves(db, stock_case) if m.source_id == later
                    and m.source_type == "purchase_order_reversal"]
    finally:
        db.rollback()
    assert _snapshot(db) == before


@pytest.mark.parametrize("return_day", ["2026-06-01", "2026-06-02"])
def test_real_purchase_return_allows_original_day_and_later_day(client, db, stock_case, return_day):
    aid, h, pid, _, _ = stock_case
    oid = _purchase(client, stock_case, "2026-06-01", 2, "50", "origin-for-return")
    _assert_pool(db, stock_case, 2, "100")
    result = client.post(f"/api/purchases/{oid}/return", headers=h, json={
        "return_date": return_day, "reason": "合成实际部分退货", "idempotency_key": f"return-{return_day}",
        "items": [{"product_id": pid, "quantity": 1}],
    })
    assert result.status_code == 200, result.text
    _assert_pool(db, stock_case, 1, "50")
    reversal, = [m for m in _moves(db, stock_case) if m.source_type == "purchase_order_reversal"]
    assert (reversal.quantity_l1, reversal.total_cost_l2, reversal.move_date_l1.date(),
            reversal.ref_source_id) == (-1, Decimal("50"), date.fromisoformat(return_day), oid)
    assert db.query(models.PurchaseOrder).filter_by(account_id=aid, id=oid).one().status == "completed"
