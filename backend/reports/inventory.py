"""报表存货取数：正式总账优先，旧无凭证库存仍走原库存流水汇总。"""
from decimal import Decimal

from domain.ledger_sign import signed_by_side
from utils import _d
from account_codes import INVENTORY_COMPONENT_CODES


def stock_components(moves):
    """按商品聚合 StockMove：返回 ({product_id: (quantity, value)}, move_ids)。

    唯一 L2 聚合实现；报表、对账、资产负债表、审计检查都从这里取数。
    """
    aggregates = {}
    move_ids = []
    for move in moves:
        quantity, value = aggregates.get(move.product_id, (Decimal('0'), Decimal('0')))
        delta = _d(move.quantity_l1)
        quantity += delta
        value += abs(_d(move.total_cost_l2)) * (Decimal('1') if delta > 0 else Decimal('-1'))
        aggregates[move.product_id] = quantity, value
        move_ids.append(('stock_move', move.id))
    return aggregates, move_ids


def stock_value(snapshot):
    aggregates, move_ids = stock_components(snapshot.stock_moves())
    return sum((value for quantity, value in aggregates.values() if quantity > 0), Decimal('0')), move_ids


def sum_abs_cost(moves):
    """StockMove.total_cost_l2 的绝对值合计（退货成本等非估值场景）。"""
    return sum((abs(_d(move.total_cost_l2)) for move in moves), Decimal('0'))


def inventory_value(snapshot):
    value = Decimal('0')
    ids = []
    for code in INVENTORY_COMPONENT_CODES:
        debit, credit, line_ids = snapshot.trace_cum_dc(code)
        value += signed_by_side(debit, credit, 'debit')
        ids.extend(line_ids)
    if ids:
        return value, ids
    return stock_value(snapshot)
