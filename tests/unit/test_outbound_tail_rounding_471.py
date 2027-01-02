"""#471 出库引擎层：清空时按剩余可结转成本结转并保留舍入依据。"""
from datetime import datetime
from decimal import Decimal

import pytest

from engine_inventory import InventoryEngine
from errors import BusinessError, ErrorCode
from models import Inventory, Product, StockMove


def _seed(db, quantity, average_cost, total_value):
    product = Product(
        id=1, account_id=1, name="尾差测试商品", sku="TAIL-001",
        purchase_price_l3=Decimal("10"), sale_price_l3=Decimal("20"),
        track_inventory_l3=True,
    )
    db.add(product)
    db.add(Inventory(
        account_id=1, product_id=1, quantity_l4=quantity,
        average_cost_l4=average_cost, total_value_l4=total_value,
    ))
    # AS-03：库存缓存必须与 StockMove 求和对齐，先落一笔期初入库流水
    db.add(StockMove(
        account_id=1, product_id=1, quantity_l1=Decimal(quantity),
        unit_cost_l2=average_cost, total_cost_l2=total_value,
        source_type="purchase_order", source_id=1,
        move_date_l1=datetime(2026, 6, 1),
    ))
    db.flush()
    return product


def test_last_outbound_absorbs_remaining_value_and_keeps_basis(db):
    _seed(db, 2, Decimal("10.005000"), Decimal("20.01"))
    engine = InventoryEngine(db)

    first = engine.outbound(
        account_id=1, product_id=1, quantity=1,
        source_type="sale_order", source_id=1, operator="user",
        move_date=datetime(2026, 6, 20),
    )
    assert first == Decimal("10.005000")
    inv = db.query(Inventory).one()
    assert (inv.quantity_l4, Decimal(str(inv.total_value_l4))) == (1, Decimal("10.00"))

    second = engine.outbound(
        account_id=1, product_id=1, quantity=1,
        source_type="sale_order", source_id=2, operator="user",
        move_date=datetime(2026, 6, 21),
    )
    assert second == Decimal("10.00")
    db.expire_all()
    inv = db.query(Inventory).one()
    assert (inv.quantity_l4, Decimal(str(inv.total_value_l4))) == (0, Decimal("0.00"))
    assert Decimal(str(inv.average_cost_l4)) == Decimal("0")

    moves = db.query(StockMove).order_by(StockMove.id).all()
    assert [Decimal(str(m.total_cost_l2)) for m in moves] == [
        Decimal("20.01"), Decimal("10.01"), Decimal("10.00")]
    assert moves[1].cost_basis_json is None
    assert moves[2].unit_cost_l2 == Decimal("10.000000")
    assert moves[2].cost_basis_json == {
        "rule": "last_outbound_remaining_value",
        "quantity": "1",
        "average_cost": "10.005000",
        "computed_cost": "10.01",
        "remaining_value": "10.00",
        "booked_cost": "10.00",
        "rounding_tail": "-0.01",
        "rounding": "ROUND_HALF_UP/0.01",
    }


def test_one_shot_outbound_matching_book_value_has_no_basis(db):
    _seed(db, 20, Decimal("10.005000"), Decimal("200.10"))
    unit_cost = InventoryEngine(db).outbound(
        account_id=1, product_id=1, quantity=20,
        source_type="sale_order", source_id=1, operator="user",
        move_date=datetime(2026, 6, 20),
    )
    assert unit_cost == Decimal("10.005000")
    move = db.query(StockMove).order_by(StockMove.id.desc()).first()
    assert Decimal(str(move.total_cost_l2)) == Decimal("200.10")
    assert move.cost_basis_json is None


def test_non_last_outbound_capped_at_remaining_value(db):
    _seed(db, 6, Decimal("0.005000"), Decimal("0.03"))
    engine = InventoryEngine(db)
    returned = [
        engine.outbound(
            account_id=1, product_id=1, quantity=1,
            source_type="sale_order", source_id=i + 1, operator="user",
            move_date=datetime(2026, 6, 20),
        )
        for i in range(6)
    ]
    assert returned == [Decimal("0.005000")] * 3 + [Decimal("0")] * 3
    db.expire_all()
    inv = db.query(Inventory).one()
    assert (inv.quantity_l4, Decimal(str(inv.total_value_l4))) == (0, Decimal("0.00"))

    moves = db.query(StockMove).filter(StockMove.quantity_l1 < 0).order_by(StockMove.id).all()
    assert [Decimal(str(m.total_cost_l2)) for m in moves] == [
        Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00")]
    assert sum(Decimal(str(m.total_cost_l2)) for m in moves) == Decimal("0.03")
    assert moves[3].cost_basis_json["rule"] == "remaining_value_cap"
    assert moves[3].cost_basis_json["rounding_tail"] == "-0.01"
    assert moves[5].cost_basis_json["rule"] == "last_outbound_remaining_value"


def test_negative_book_value_outbound_rejected_without_move(db):
    _seed(db, 2, Decimal("10"), Decimal("-0.01"))
    db.commit()
    with pytest.raises(BusinessError) as exc:
        InventoryEngine(db).outbound(
            account_id=1, product_id=1, quantity=1,
            source_type="sale_order", source_id=1, operator="user",
            move_date=datetime(2026, 6, 20),
        )
    assert exc.value.code == ErrorCode.INVENTORY_COST_BASIS_INVALID
    db.rollback()
    assert db.query(StockMove).filter(StockMove.quantity_l1 < 0).count() == 0
    inv = db.query(Inventory).one()
    assert (inv.quantity_l4, Decimal(str(inv.total_value_l4))) == (2, Decimal("-0.01"))


def test_actual_movement_amount_cannot_be_replaced_by_inconsistent_cache_average(db):
    _seed(db, 2, Decimal("999.000000"), Decimal("20.01"))
    db.commit()
    with pytest.raises(BusinessError) as exc:
        InventoryEngine(db).outbound(account_id=1,product_id=1,quantity=1,
            source_type="sale_order",source_id=1,operator="user",
            move_date=datetime(2026, 6, 20))
    assert exc.value.code == ErrorCode.INVENTORY_COST_BASIS_INVALID
    db.rollback()
    assert db.query(StockMove).count() == 1
    inv = db.query(Inventory).one()
    assert (inv.quantity_l4, inv.total_value_l4, inv.average_cost_l4) == (
        2, Decimal("20.01"), Decimal("999.000000"))


def test_fractional_outbound_never_truncates_physical_integer_quantity(db):
    product = _seed(db, 2, Decimal("10.005000"), Decimal("20.01"))
    with pytest.raises(BusinessError) as exc:
        InventoryEngine(db).prepare_outbound_cost(1, product, Decimal("0.5"), move_date=datetime(2026, 6, 20))
    assert exc.value.code == ErrorCode.INVENTORY_COST_BASIS_INVALID
    assert db.query(StockMove).count() == 1
    assert db.query(Inventory).one().quantity_l4 == 2
