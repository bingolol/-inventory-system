"""采购冲回的库存价值池守卫 — 事件/编排/退货几条冲回路线共用

库存池被销售出库按移动加权消耗后，采购冲回按原流水成本（或退货分摊成本）
回冲可能超过当前账面价值，把 Inventory.total_value_l4 冲成负数。守卫按行
累计检查：冲回金额超过剩余可用价值 + MONEY_TOLERANCE 即抛错拒绝；
数量不足场景仍由引擎的 INVENTORY_INSUFFICIENT 兜底。

三条调用路线：
- 取消事件路径（commands/orders/_event_handlers.py 的取消事件处理器）
- 明细更新路线的取消形态（commands/orders/_purchase.py：items+status=cancelled、
  整单字段改 cancelled）
- 采购退货路线（_purchase.return_purchase_order 与红字级联
  _red_cascade._cascade_purchase / _cascade._cascade_purchase）
"""
from decimal import Decimal, ROUND_HALF_UP

import models
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from utils.price import MONEY_QUANT, MONEY_TOLERANCE, line_amount_from


def purchase_reversal_cost(db, order, product_id, quantity):
    """取消/整单冲回时该行将冲回的金额，与 engine_inventory.reverse(force=True) 的
    取数与折算同源：取该单该商品最近一条正向入库 StockMove 的 total_cost_l2，
    单价 = total_cost/|数量|（MONEY_QUANT 舍入），冲回金额 = line_amount_from(冲回数量, 单价)。
    无原始流水时返回 None，交给引擎的「找不到原始库存流水」报错。
    """
    original = db.query(models.StockMove).filter(
        models.StockMove.source_type == EntityType.PURCHASE_ORDER.value,
        models.StockMove.source_id == order.id,
        models.StockMove.product_id == product_id,
    ).order_by(models.StockMove.id.desc()).first()
    if original is None:
        return None
    orig_qty = abs(Decimal(str(original.quantity_l1)))
    orig_total_cost = Decimal(str(original.total_cost_l2))
    if orig_qty == 0:
        return Decimal("0")
    effective_unit_cost = (orig_total_cost / orig_qty).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP)
    return line_amount_from(Decimal(str(quantity)), effective_unit_cost)


def _remaining_pool_value(db, account_id, product_id):
    inv = db.query(models.Inventory).filter(
        models.Inventory.account_id == account_id,
        models.Inventory.product_id == product_id,
    ).first()
    return (Decimal(str(inv.total_value_l4))
            if inv and inv.total_value_l4 is not None else Decimal("0"))


def _reject(order, product_id, product_name, current_value, reversal_cost):
    raise BusinessError(
        code=ErrorCode.PURCHASE_CANCEL_COST_POOL_INSUFFICIENT,
        data={
            "order_no": order.order_no,
            "order_id": order.id,
            "product_id": product_id,
            "product_name": product_name,
            "current_value": current_value,
            "reversal_amount": reversal_cost,
        },
    )


def ensure_purchase_cancel_pool_can_absorb(db, account_id, order):
    """整单取消前守卫：冲回金额超过当前库存价值时拒绝。

    库存池被销售出库按移动加权消耗后，取消采购按原流水成本冲回可能超过当前
    账面价值，把 Inventory.total_value_l4 冲成负数。按行累计检查（同一商品的
    多行共享同一个池，前一行冲回后可用价值递减），任一行冲回金额超过剩余
    可用价值 + MONEY_TOLERANCE 即抛错拒绝整单取消；数量不足场景仍由引擎的
    INVENTORY_INSUFFICIENT 兜底，红字退货路线（设计内的售后冲回）不走本守卫。
    """
    available = {}
    for item in order.items:
        product = db.get(models.Product, item.product_id)
        if not (product and product.track_inventory_l3):
            continue
        reversal_cost = purchase_reversal_cost(db, order, item.product_id, item.quantity_l1)
        if reversal_cost is None:
            continue
        if item.product_id not in available:
            available[item.product_id] = _remaining_pool_value(db, account_id, item.product_id)
        if reversal_cost > available[item.product_id] + MONEY_TOLERANCE:
            _reject(order, item.product_id, product.name,
                    available[item.product_id], reversal_cost)
        available[item.product_id] -= reversal_cost


def ensure_purchase_return_line_can_absorb(db, account_id, order, product_id,
                                           reversal_cost, available):
    """退货路线单行守卫：该行冲回金额超过剩余可用价值时拒绝（与整单取消同口径）。

    available 是跨行共享的「商品 → 剩余可用价值」缓存，调用方在同一张单的
    退货循环里传入同一个 dict；行间累计扣减与整单取消守卫一致。守卫只在
    冲回 > 剩余价值时拦，未售出、池充足的部分退货照常通过。
    """
    product = db.get(models.Product, product_id)
    if not (product and product.track_inventory_l3):
        return
    if reversal_cost is None:
        return
    if product_id not in available:
        available[product_id] = _remaining_pool_value(db, account_id, product_id)
    if reversal_cost > available[product_id] + MONEY_TOLERANCE:
        raise BusinessError(
            code=ErrorCode.PURCHASE_RETURN_COST_POOL_INSUFFICIENT,
            data={
                "order_no": order.order_no,
                "order_id": order.id,
                "product_id": product_id,
                "product_name": product.name,
                "current_value": available[product_id],
                "reversal_amount": reversal_cost,
            },
        )
    available[product_id] -= reversal_cost
