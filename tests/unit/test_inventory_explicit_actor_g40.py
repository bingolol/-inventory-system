"""Low-level stock entry points cannot run with an invented operation actor."""
from datetime import datetime
from decimal import Decimal
from functools import partial
from inspect import signature

import pytest

from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from models import Inventory, StockMove
from operation_result import EntityType
from services.opening_balance_rebuild import reverse_opening_stock_moves
from tests.factories import ensure_default_account, make_product


@pytest.fixture
def stock(db):
    # Isolated engine fixture. The actual production command supplies its
    # authenticated operator; this lower-level test concerns data and actor
    # propagation, not the separate authorization boundary.
    ensure_default_account(db, account_id=1)
    product = make_product(db, 1, name="合成明确操作人库存")
    engine = InventoryEngine(db)
    day = datetime(2026, 6, 1)
    purchase = EntityType.PURCHASE_ORDER.value
    sale = EntityType.SALE_ORDER.value
    engine.inbound(1, product.id, 5, Decimal("10"), purchase, 11,
                   operator="fixture-stock", move_date=day)
    calls = {
        "inbound": partial(engine.inbound, 1, product.id, 1, Decimal("10"), purchase, 12, move_date=day),
        "outbound": partial(engine.outbound, 1, product.id, 1, sale, 13, move_date=day),
        "record_outbound": partial(engine._record_outbound, 1, product.id, 1, sale, 14, move_date=day),
        "force_inbound": partial(engine.force_inbound, 1, product.id, 1, Decimal("10"),
                                 purchase, 11, move_date=day),
        "force_outbound": partial(engine.force_outbound, 1, product.id, 1, sale, 15, move_date=day),
        "adjust_value": partial(engine.adjust_value, 1, product.id, Decimal("1"),
                                EntityType.PURCHASE_INVOICE_SUPPLEMENT.value, 16, move_date=day),
        "reverse": partial(engine.reverse, 1, product.id, 1, Decimal("10"), purchase, 11,
                           move_date=day),
    }
    return product.id, calls


def snapshot(db):
    db.flush()
    return {
        model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
        for model in (Inventory, StockMove)
    }


@pytest.mark.parametrize("case", ("inbound", "outbound", "record_outbound", "force_inbound",
                                 "force_outbound", "adjust_value", "reverse"))
def test_missing_or_invalid_stock_actor_leaves_actual_rows_unchanged(db, stock, case):
    _, calls = stock
    before = snapshot(db)
    with pytest.raises(TypeError, match="operator"):
        calls[case]()
    assert snapshot(db) == before
    for invalid in (None, "", "   ", 42):
        with pytest.raises(BusinessError) as exc:
            calls[case](operator=invalid)
        assert exc.value.code == ErrorCode.OPERATOR_NOT_IDENTIFIED
        assert snapshot(db) == before


def test_explicit_stock_actor_keeps_actual_cost_and_movement_chain(db, stock):
    product, calls = stock
    calls["inbound"](operator="fixture-stock")
    calls["outbound"](operator="fixture-stock")
    calls["reverse"](operator="fixture-stock")
    inventory = db.query(Inventory).filter_by(account_id=1, product_id=product).one()
    assert (inventory.quantity_l4, inventory.total_value_l4) == (4, Decimal("40"))
    moves = db.query(StockMove).filter_by(account_id=1, product_id=product).order_by(StockMove.id).all()
    assert [row.quantity_l1 for row in moves] == [5, 1, -1, -1]
    assert [row.total_cost_l2 for row in moves] == list(map(Decimal, ("50", "10", "10", "10")))


def test_opening_stock_reversal_also_requires_an_operator():
    assert signature(reverse_opening_stock_moves).parameters["operator"].default is signature(
        reverse_opening_stock_moves).parameters["operator"].empty
