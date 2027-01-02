"""All inventory writers respect dated cost chains, without rewriting prior facts."""
from datetime import datetime
from decimal import Decimal

import pytest

from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from models import Inventory, StockMove
from tests.factories import ensure_default_account, make_product


def day(month, date):
    return datetime(2026, month, date)


@pytest.fixture
def stock(db):
    ensure_default_account(db, account_id=1, name="时点测试", code="dated-change")
    product = make_product(db, 1)
    return db, product.id, InventoryEngine(db)


def snapshot(db, pid):
    inv = db.query(Inventory).filter_by(account_id=1, product_id=pid).one()
    moves = db.query(StockMove).filter_by(account_id=1, product_id=pid).order_by(StockMove.id).all()
    return (inv.quantity_l4, inv.total_value_l4, inv.average_cost_l4,
            [(m.id, m.source_type, m.source_id, m.quantity_l1,
              m.unit_cost_l2, m.total_cost_l2, m.move_date_l1) for m in moves])


@pytest.mark.parametrize("action", ["adjust", "reverse"])
def test_backdated_change_cannot_reprice_later_sale(stock, action):
    db, pid, engine = stock
    engine.inbound(1, pid, 2, Decimal("50"), "purchase_order", 1,
                   operator="fixture-stock", move_date=day(5, 1))
    engine.outbound(1, pid, 1, "sale_order", 2,
                    operator="fixture-stock", move_date=day(6, 2))
    # Another receipt makes the current pool look sufficient even for a
    # historical purchase reversal. That does not fix the earlier negative day.
    engine.inbound(1, pid, 2, Decimal("100"), "purchase_order", 3,
                   operator="fixture-stock", move_date=day(6, 5))
    before = snapshot(db, pid)
    with pytest.raises(BusinessError) as exc:
        if action == "adjust":
            engine.adjust_value(1, pid, Decimal("20"), "purchase_invoice_supplement", 4,
                                operator="fixture-stock", move_date=day(5, 20))
        else:
            engine.reverse(1, pid, 2, Decimal("50"), "purchase_order", 1,
                           operator="fixture-stock", move_date=day(5, 20))
    assert exc.value.code == ErrorCode.INVENTORY_COST_BASIS_INVALID
    assert "已记成本" in exc.value.data["details"]
    assert snapshot(db, pid) == before


def test_value_adjustment_before_only_fixed_receipts_rebuilds_current_pool(stock):
    db, pid, engine = stock
    engine.inbound(1, pid, 2, Decimal("50"), "purchase_order", 1,
                   operator="fixture-stock", move_date=day(5, 1))
    engine.inbound(1, pid, 2, Decimal("100"), "purchase_order", 2,
                   operator="fixture-stock", move_date=day(6, 1))
    engine.adjust_value(1, pid, Decimal("20"), "purchase_invoice_supplement", 3,
                        operator="fixture-stock", move_date=day(5, 20))
    qty, value, avg, moves = snapshot(db, pid)
    assert (qty, value, avg) == (4, Decimal("320"), Decimal("80"))
    assert moves[-1][3:6] == (0, Decimal("60"), Decimal("20"))
    assert engine.outbound(1, pid, 1, "sale_order", 4,
                           operator="fixture-stock", move_date=day(6, 2)) == Decimal("80")


def test_sale_reversal_before_only_fixed_receipts_rebuilds_current_pool(stock):
    db, pid, engine = stock
    engine.inbound(1, pid, 2, Decimal("50"), "purchase_order", 1,
                   operator="fixture-stock", move_date=day(5, 1))
    engine.outbound(1, pid, 1, "sale_order", 2,
                    operator="fixture-stock", move_date=day(5, 10))
    engine.inbound(1, pid, 2, Decimal("100"), "purchase_order", 3,
                   operator="fixture-stock", move_date=day(6, 1))
    engine.reverse(1, pid, 1, Decimal("50"), "sale_order", 2,
                   operator="fixture-stock", move_date=day(5, 20))
    qty, value, avg, moves = snapshot(db, pid)
    assert (qty, value, avg) == (4, Decimal("300"), Decimal("75"))
    assert moves[-1][3:6] == (1, Decimal("50"), Decimal("50"))
    assert engine.outbound(1, pid, 1, "sale_order", 4,
                           operator="fixture-stock", move_date=day(6, 2)) == Decimal("75")
