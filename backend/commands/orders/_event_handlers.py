"""订单领域事件业务处理器

把销售/采购单与库存、财务的联动从 _lifecycle.py 迁移到 EventBus，
使 OrderLifecycle 只负责 entity 创建与状态转换，业务副作用通过事件 seam 解耦。

handler 优先级约定：
  10 库存处理（必须先出库/入库，才能拿到 unit_cost 生成凭证）
  20 收付款冲销
  30 财务凭证生成/冲红
 100 审计日志（handlers.py 中注册）
"""

from decimal import Decimal, ROUND_HALF_UP

import models
from commands.reversal_ops import reverse_payments, reverse_receipts
from crud.products import get_product
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from enums import OrderStatus
from errors import BusinessError, ErrorCode
from events import on
from operation_result import EntityType
from utils.price import MONEY_QUANT, MONEY_TOLERANCE, line_amount_from


PRIORITY_INVENTORY = 10
PRIORITY_RECEIPT = 20
PRIORITY_FINANCE = 30


# ═══════════════════════════════════════════════════════════
# 销售单创建
# ═══════════════════════════════════════════════════════════

@on("sale_order.created", priority=PRIORITY_INVENTORY)
def handle_sale_order_created_inventory(
    *, db, account_id, operator, order, deduct_inventory=True, **kwargs
):
    """销售单创建：库存出库并回写 unit_cost"""
    if order.status == OrderStatus.SUSPENDED:
        # #83：未来日期挂起单据不进库存；到期确认后会再次触发本事件。
        return
    if not deduct_inventory:
        for item in order.items:
            item.set_calculated_cost(Decimal("0"))
        return

    eng = InventoryEngine(db)
    for item in order.items:
        product = get_product(db, account_id, item.product_id)
        if product and product.track_inventory_l3:
            unit_cost = eng.outbound(
                account_id=account_id,
                product_id=item.product_id,
                quantity=item.quantity_l1,
                source_type=EntityType.SALE_ORDER.value,
                source_id=order.id,
                operator=operator,
                move_date=order.sale_date_l1,
            )
            item.set_calculated_cost(unit_cost)
        else:
            item.set_calculated_cost(Decimal("0"))


@on("sale_order.created", priority=PRIORITY_FINANCE)
def handle_sale_order_created_finance(*, db, account_id, order, **kwargs):
    """销售单创建：生成销售凭证"""
    if order.status == OrderStatus.SUSPENDED:
        return
    FinanceEngine(db, account_id).record_sale(order)


# ═══════════════════════════════════════════════════════════
# 采购单创建
# ═══════════════════════════════════════════════════════════

@on("purchase_order.created", priority=PRIORITY_INVENTORY)
def handle_purchase_order_created_inventory(
    *, db, account_id, operator, order, **kwargs
):
    """采购单创建：库存入库（成本口径与采购凭证一致）"""
    if order.status == OrderStatus.SUSPENDED:
        # #83：未来日期挂起单据不入库；到期确认后会再次触发本事件。
        return
    eng = InventoryEngine(db)
    finance = FinanceEngine(db, account_id)
    _, costs = finance.purchase_cost_basis(order)
    ordered_items = sorted(order.items, key=lambda item: item.id)
    for index, item in enumerate(ordered_items):
        product = get_product(db, account_id, item.product_id)
        if product and product.track_inventory_l3:
            unit_cost = item.unit_price_l1
            if costs is not None:
                # 不可抵扣进项进入存货成本；与采购凭证用同一已确认金额分摊。
                unit_cost = costs[index] / item.quantity_l1
            eng.inbound(
                account_id=account_id,
                product_id=item.product_id,
                quantity=item.quantity_l1,
                unit_price=unit_cost,
                source_type=EntityType.PURCHASE_ORDER.value,
                source_id=order.id,
                tax_rate=item.tax_rate_l1,
                operator=operator,
                move_date=order.purchase_date_l1,
            )


@on("purchase_order.created", priority=PRIORITY_FINANCE)
def handle_purchase_order_created_finance(*, db, account_id, order, **kwargs):
    """采购单创建：生成采购凭证"""
    if order.status == OrderStatus.SUSPENDED:
        return
    FinanceEngine(db, account_id).record_purchase(order)


# ═══════════════════════════════════════════════════════════
# 销售单取消 / 删除
# ═══════════════════════════════════════════════════════════

@on("sale_order.cancelled", priority=PRIORITY_INVENTORY)
@on("sale_order.deleted", priority=PRIORITY_INVENTORY)
def handle_sale_order_cancel_inventory(
    *, db, account_id, operator, order, old_status, **kwargs
):
    """销售单取消/删除：冲回库存"""
    if old_status != OrderStatus.COMPLETED:
        return
    eng = InventoryEngine(db)
    for item in order.items:
        eng.reverse(
            account_id=account_id,
            product_id=item.product_id,
            quantity=item.quantity_l1,
            unit_cost=item.unit_cost_l2 or Decimal("0"),
            source_type=EntityType.SALE_ORDER.value,
            source_id=order.id,
            operator=operator,
            force=True,
        )


@on("sale_order.cancelled", priority=PRIORITY_RECEIPT)
@on("sale_order.deleted", priority=PRIORITY_RECEIPT)
def handle_sale_order_cancel_receipts(*, db, account_id, order, **kwargs):
    """销售单取消/删除：冲回收款"""
    reverse_receipts(db, account_id, order.id)


@on("sale_order.cancelled", priority=PRIORITY_FINANCE)
@on("sale_order.deleted", priority=PRIORITY_FINANCE)
def handle_sale_order_cancel_finance(*, db, account_id, order, old_status, **kwargs):
    """销售单取消/删除：冲红销售凭证"""
    if old_status != OrderStatus.COMPLETED:
        return
    FinanceEngine(db, account_id).reverse_sale(order.id, force=True)


# ═══════════════════════════════════════════════════════════
# 采购单取消 / 删除
# ═══════════════════════════════════════════════════════════

def _cancel_reversal_cost(db, order, product_id, quantity):
    """整单取消时该行将冲回的金额，与 engine_inventory.reverse(force=True) 的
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


def _ensure_cancel_pool_can_absorb_reversal(db, account_id, order):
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
        reversal_cost = _cancel_reversal_cost(db, order, item.product_id, item.quantity_l1)
        if reversal_cost is None:
            continue
        if item.product_id not in available:
            inv = db.query(models.Inventory).filter(
                models.Inventory.account_id == account_id,
                models.Inventory.product_id == item.product_id,
            ).first()
            current_value = (Decimal(str(inv.total_value_l4))
                             if inv and inv.total_value_l4 is not None else Decimal("0"))
            available[item.product_id] = current_value
        if reversal_cost > available[item.product_id] + MONEY_TOLERANCE:
            raise BusinessError(
                code=ErrorCode.PURCHASE_CANCEL_COST_POOL_INSUFFICIENT,
                data={
                    "order_no": order.order_no,
                    "order_id": order.id,
                    "product_id": item.product_id,
                    "product_name": product.name,
                    "current_value": available[item.product_id],
                    "reversal_amount": reversal_cost,
                },
            )
        available[item.product_id] -= reversal_cost


@on("purchase_order.cancelled", priority=PRIORITY_INVENTORY)
@on("purchase_order.deleted", priority=PRIORITY_INVENTORY)
def handle_purchase_order_cancel_inventory(
    *, db, account_id, operator, order, old_status, **kwargs
):
    """采购单取消/删除：冲回库存"""
    if old_status != OrderStatus.COMPLETED:
        return
    _ensure_cancel_pool_can_absorb_reversal(db, account_id, order)
    eng = InventoryEngine(db)
    for item in order.items:
        product = db.get(models.Product, item.product_id)
        if product and product.track_inventory_l3:
            eng.reverse(
                account_id=account_id,
                product_id=item.product_id,
                quantity=item.quantity_l1,
                unit_cost=Decimal("0"),
                source_type=EntityType.PURCHASE_ORDER.value,
                source_id=order.id,
                operator=operator,
                force=True,
            )


@on("purchase_order.cancelled", priority=PRIORITY_RECEIPT)
@on("purchase_order.deleted", priority=PRIORITY_RECEIPT)
def handle_purchase_order_cancel_payments(*, db, account_id, order, **kwargs):
    """采购单取消/删除：冲回付款"""
    reverse_payments(db, account_id, order.id)


@on("purchase_order.cancelled", priority=PRIORITY_RECEIPT)
@on("purchase_order.deleted", priority=PRIORITY_RECEIPT)
def handle_purchase_order_cancel_advance(*, db, account_id, order, **kwargs):
    """采购单取消/删除：关账个人垫付明细（有未冲红偿还时阻止）。

    2241 口径（快捷采购）防止双重借记；2202 口径（收件代付）同时红冲其
    "借 2202 / 贷 2241"凭证，避免 2241 悬挂、按人欠款虚增。
    """
    from services.personal_advance_link import close_purchase_advance, ensure_purchase_advance_can_reverse
    ensure_purchase_advance_can_reverse(db, account_id, order)
    close_purchase_advance(db, account_id, order)


@on("purchase_order.cancelled", priority=PRIORITY_FINANCE)
@on("purchase_order.deleted", priority=PRIORITY_FINANCE)
def handle_purchase_order_cancel_finance(*, db, account_id, order, old_status, **kwargs):
    """采购单取消/删除：冲红采购凭证"""
    if old_status != OrderStatus.COMPLETED:
        return
    FinanceEngine(db, account_id).reverse_purchase(order.id, force=True)


# ═══════════════════════════════════════════════════════════
# 销售单恢复
# ═══════════════════════════════════════════════════════════

@on("sale_order.restored", priority=PRIORITY_INVENTORY)
def handle_sale_order_restored_inventory(
    *, db, account_id, operator, order, **kwargs
):
    """恢复销售单：重新出库"""
    eng = InventoryEngine(db)
    for item in order.items:
        product = get_product(db, account_id, item.product_id)
        if product and product.track_inventory_l3:
            unit_cost = eng.force_outbound(
                account_id=account_id,
                product_id=item.product_id,
                quantity=item.quantity_l1,
                source_type=EntityType.SALE_ORDER.value,
                source_id=order.id,
                operator=operator,
                move_date=order.sale_date_l1,
            )
            item.set_calculated_cost(unit_cost)
        else:
            item.set_calculated_cost(Decimal("0"))


@on("sale_order.restored", priority=PRIORITY_FINANCE)
def handle_sale_order_restored_finance(*, db, account_id, order, **kwargs):
    """恢复销售单：重建销售凭证"""
    FinanceEngine(db, account_id).record_sale(order, force=True)
