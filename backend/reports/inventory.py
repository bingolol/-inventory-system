"""报表存货取数：正式总账优先，旧无凭证库存仍走原库存流水汇总。"""
from decimal import Decimal

from domain.ledger_sign import signed_by_side
from utils import _d
from utils.price import ROUND_HALF_UP
from account_codes import INVENTORY_COMPONENT_CODES


def signed_stock_cost_case():
    """StockMove 成本定号的 SQL 表达式：stock_components 的 SQL 形态，唯一第二实现。

    total_cost_l2 是金额绝对值，定号只看 quantity_l1（与 AS-03、balance_sheet 同一写法）；
    quantity_l1 == 0 是纯价值调整（GT-D07 补票价税分离），金额本身已带符号，按带符号参与聚合。
    SQL 聚合要写这条口径时只能引用本函数，不得再抄 CASE（get_overview 与 business_readiness）。
    """
    from sqlalchemy import case as sql_case
    from sqlalchemy import func as sql_func
    from models import StockMove
    return sql_case(
        (StockMove.quantity_l1 > 0, sql_func.abs(StockMove.total_cost_l2)),
        (StockMove.quantity_l1 == 0, StockMove.total_cost_l2),
        else_=-sql_func.abs(StockMove.total_cost_l2),
    )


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
        if delta == 0:
            # 纯价值调整（补票价税分离等）：数量为 0，成本按带符号金额参与聚合
            value += _d(move.total_cost_l2)
        else:
            value += abs(_d(move.total_cost_l2)) * (Decimal('1') if delta > 0 else Decimal('-1'))
        aggregates[move.product_id] = quantity, value
        move_ids.append(('stock_move', move.id))
    return aggregates, move_ids


def excluded_negative_stock(aggregates):
    """净数量 ≤ 0 且 value ≠ 0 的商品：不进存货估值的被排除项。

    排除本身是估值口径（负数量不是资产），静默是呈现缺陷（#248 D4）：
    估值的钱被丢掉了，用户却看不到。消费方必须把返回项送进显式警告通道。
    """
    return {product_id: (quantity, value)
            for product_id, (quantity, value) in aggregates.items()
            if quantity <= 0 and value != 0}


def stock_value(snapshot):
    aggregates, move_ids = stock_components(snapshot.stock_moves())
    return sum((value for quantity, value in aggregates.values() if quantity > 0), Decimal('0')), move_ids


def negative_stock_warnings(snapshot):
    """D4 警告通道：被排除出估值的负库存商品，逐个写明商品与丢弃金额。

    与 stock_value 共用 stock_components 聚合与 excluded_negative_stock 判据，
    同一条路径「过滤」与「警告」成对出现；调用方（报送底稿）把返回项并入
    precheck.issues，无警告输出的同路径视为未修。
    """
    aggregates, _ = stock_components(snapshot.stock_moves())
    excluded = excluded_negative_stock(aggregates)
    if not excluded:
        return []
    from models import Product
    names = {row.id: row.name for row in snapshot.session.query(Product).filter(
        Product.id.in_(excluded)).all()}
    warnings = []
    for product_id, (quantity, value) in sorted(excluded.items()):
        name = names.get(product_id) or f'商品#{product_id}'
        warnings.append({
            'code': 'negative_stock_excluded',
            'item': f'{name}库存',
            'amount': str(abs(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
            'message': (f'商品「{name}」库存净数量 {quantity}、对应成本 {abs(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)} 元'
                        f'未计入存货估值（净数量不大于0），请核对退货、更正或调整单据；'
                        f'这部分金额被排除而非归零，不能当作已估值'),
        })
    return warnings


def sum_abs_cost(moves):
    """StockMove.total_cost_l2 的绝对值合计（退货成本等非估值场景）。"""
    return sum((abs(_d(move.total_cost_l2)) for move in moves), Decimal('0'))


def inventory_value(snapshot):
    value = Decimal('0')
    ids = []
    for code in INVENTORY_COMPONENT_CODES:
        # 前缀聚合与 BS 存货其中行同口径（#248 D2）：组成科目建了子科目而
        # 分录记在子科目上时，精确匹配会让第 9 行取到空。
        debit, credit, line_ids = snapshot.trace_cum_dc_prefix(code)
        value += signed_by_side(debit, credit, 'debit')
        ids.extend(line_ids)
    if ids:
        return value, ids
    return stock_value(snapshot)
