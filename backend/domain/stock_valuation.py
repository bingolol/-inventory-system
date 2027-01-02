"""Shared StockMove quantity/value projection, below business and reporting consumers.

Quantity is the direction for ordinary stock movements. Only zero-quantity
value adjustments carry their own signed cost. Python and SQL use that same
rule; reading reports, accounts, order state, or caches is not part of it.
"""
from collections import defaultdict
from decimal import Decimal

from utils import to_decimal


def stock_move_delta(move):
    """Return the quantity and signed value of one supplied movement."""
    quantity = to_decimal(move.quantity_l1)
    amount = to_decimal(move.total_cost_l2)
    if quantity == 0:
        return quantity, amount
    return quantity, abs(amount) * (Decimal("1") if quantity > 0 else Decimal("-1"))


def stock_components(moves):
    """Aggregate supplied movements by product, preserving their source identities."""
    aggregates = {}
    move_ids = []
    for move in moves:
        quantity, value = aggregates.get(move.product_id, (Decimal("0"), Decimal("0")))
        delta_quantity, delta_value = stock_move_delta(move)
        aggregates[move.product_id] = quantity + delta_quantity, value + delta_value
        move_ids.append(("stock_move", move.id))
    return aggregates, move_ids


def stock_day_balances(deltas):
    """End-of-business-day cumulative quantity and value from signed facts.

    Inputs already identify the actual business day and signed movement.
    No cache, current clock, amount fallback, or source ownership is inferred.
    """
    daily = defaultdict(lambda: (Decimal("0"), Decimal("0")))
    for day, quantity, value in deltas:
        old_quantity, old_value = daily[day]
        daily[day] = old_quantity + quantity, old_value + value
    quantity = value = Decimal("0")
    balances = []
    for day in sorted(daily):
        delta_quantity, delta_value = daily[day]
        quantity += delta_quantity
        value += delta_value
        balances.append((day, quantity, value))
    return balances


def invalid_stock_balance(quantity, value):
    """Physical nonnegative stock/valuation, with no orphan zero-quantity cost."""
    return quantity < 0 or value < 0 or (quantity == 0 and value != 0)


def signed_stock_cost_case():
    """Database expression for stock_move_delta's signed value.

    Callers retain their own account/product/source/date filtering. The expression
    does not query, write, or select a ledger.
    """
    from sqlalchemy import case as sql_case, func as sql_func
    from models import StockMove

    return sql_case(
        (StockMove.quantity_l1 > 0, sql_func.abs(StockMove.total_cost_l2)),
        (StockMove.quantity_l1 == 0, StockMove.total_cost_l2),
        else_=-sql_func.abs(StockMove.total_cost_l2),
    )


def sum_abs_cost(moves):
    """Absolute original movement costs for return allocation, not net valuation."""
    return sum((abs(to_decimal(move.total_cost_l2)) for move in moves), Decimal("0"))
