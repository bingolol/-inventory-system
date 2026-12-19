"""订单领域事件业务处理器

把销售/采购单与库存、财务的联动从 _lifecycle.py 迁移到 EventBus，
使 OrderLifecycle 只负责 entity 创建与状态转换，业务副作用通过事件 seam 解耦。

handler 优先级约定：
  10 库存处理（必须先出库/入库，才能拿到 unit_cost 生成凭证）
  20 收付款冲销
  30 财务凭证生成/冲红
 100 审计日志（handlers.py 中注册）
"""

from decimal import Decimal

import models
from commands.reversal_ops import reverse_payments, reverse_receipts
from crud.products import get_product
from engine_finance import FinanceEngine
from engine_inventory import InventoryEngine
from enums import OrderStatus
from errors import BusinessError, ErrorCode
from events import on
from operation_result import EntityType
from services.purchase_pool_guard import ensure_purchase_cancel_pool_can_absorb


PRIORITY_INVENTORY = 10
PRIORITY_RECEIPT = 20
PRIORITY_FINANCE = 30


# ═══════════════════════════════════════════════════════════
# 销售单创建
# ═══════════════════════════════════════════════════════════

@on("sale_order.created", priority=PRIORITY_INVENTORY)
@on("sale_order.items_updated", priority=PRIORITY_INVENTORY)
def handle_sale_order_created_inventory(
    *, db, account_id, operator, order, deduct_inventory=True, force=False, **kwargs
):
    """销售单入账时按本次明细出库并回写成本。"""
    if order.status != OrderStatus.COMPLETED:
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
            outbound = eng.force_outbound if force else eng.outbound
            unit_cost = outbound(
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
@on("sale_order.items_updated", priority=PRIORITY_FINANCE)
def handle_sale_order_created_finance(*, db, account_id, order, force=False, **kwargs):
    """首次入账或改行冲销后生成销售凭证。"""
    if order.status != OrderStatus.COMPLETED:
        return
    FinanceEngine(db, account_id).record_sale(order, force=force)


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
        # B 类（§2.9）：商品行单位成本的 NULL 是「不知道」，缺值当 0 会静默改写库存成本
        if item.unit_cost_l2 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "unit_cost_l2", "field_label": "销售单商品行单位成本"},
            )
        eng.reverse(
            account_id=account_id,
            product_id=item.product_id,
            quantity=item.quantity_l1,
            unit_cost=item.unit_cost_l2,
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

@on("purchase_order.cancelled", priority=PRIORITY_INVENTORY)
@on("purchase_order.deleted", priority=PRIORITY_INVENTORY)
def handle_purchase_order_cancel_inventory(
    *, db, account_id, operator, order, old_status, **kwargs
):
    """采购单取消/删除：冲回库存"""
    if old_status != OrderStatus.COMPLETED:
        return
    # 池吸收守卫在共享模块（明细更新路线的取消形态与退货路线同用，R2b/B-1/B-2）
    ensure_purchase_cancel_pool_can_absorb(db, account_id, order)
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
