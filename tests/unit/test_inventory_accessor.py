"""#159 库存 L2 聚合唯一 accessor。"""
from decimal import Decimal
from types import SimpleNamespace

from reports.inventory import stock_components, stock_value, sum_abs_cost


def _move(product_id, quantity, cost, move_id):
    return SimpleNamespace(product_id=product_id, quantity_l1=quantity,
                           total_cost_l2=cost, id=move_id)


def test_stock_components_accumulates_signed_value():
    moves = [
        _move(1, 10, "100.00", 1),
        _move(1, -4, "40.00", 2),
        _move(2, 3, "30.00", 3),
        _move(2, -5, "50.00", 4),  # 净负库存不计估值
    ]
    aggregates, move_ids = stock_components(moves)

    assert aggregates[1] == (Decimal("6"), Decimal("60.00"))
    assert aggregates[2] == (Decimal("-2"), Decimal("-20.00"))
    assert move_ids == [("stock_move", 1), ("stock_move", 2), ("stock_move", 3), ("stock_move", 4)]


def test_stock_value_uses_snapshot_moves():
    moves = [_move(1, 10, "100.00", 1), _move(1, -4, "40.00", 2)]
    snapshot = SimpleNamespace(stock_moves=lambda: moves)

    value, move_ids = stock_value(snapshot)

    assert value == Decimal("60.00")
    assert len(move_ids) == 2


def test_sum_abs_cost_for_return_cost():
    moves = [_move(1, 2, "-12.50", 1), _move(1, 1, "7.50", 2)]
    assert sum_abs_cost(moves) == Decimal("20.00")
