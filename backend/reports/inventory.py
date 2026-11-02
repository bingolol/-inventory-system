"""报表存货取数：正式总账优先，旧无凭证库存仍走原库存流水汇总。"""
from decimal import Decimal

from utils import _d
from account_codes import INVENTORY_GOODS, PRODUCTION_COST, RAW_MATERIALS


def stock_value(snapshot):
    aggregates = {}
    move_ids = []
    for move in snapshot.stock_moves():
        quantity, value = aggregates.get(move.product_id, (Decimal('0'), Decimal('0')))
        delta = _d(move.quantity_l1)
        quantity += delta
        value += abs(_d(move.total_cost_l2)) * (Decimal('1') if delta > 0 else Decimal('-1'))
        aggregates[move.product_id] = quantity, value
        move_ids.append(('stock_move', move.id))
    return sum((value for quantity, value in aggregates.values() if quantity > 0), Decimal('0')), move_ids


def inventory_value(snapshot):
    value = Decimal('0')
    ids = []
    for code in (RAW_MATERIALS, PRODUCTION_COST, INVENTORY_GOODS, '1411'):
        debit, credit, line_ids = snapshot.trace_cum_dc(code)
        value += debit - credit
        ids.extend(line_ids)
    if ids:
        return value, ids
    return stock_value(snapshot)
