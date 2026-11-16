"""R2d：一次 items=[] 作废销售单恰好写一条 sale_order_reversal 流水

update_sale_items 的整单作废形态（items=[]）对已完成单走 canonical 取消路径
（与 CancelOrder 同一条事件链），冲销统一由 sale_order.cancelled 事件
驱动：库存侧恰好一条反向流水、凭证侧恰好一张冲红凭证。已发生业务的单据
不做硬删除，保留审计轨迹。
"""
import pytest
from datetime import datetime
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from commands.base import dispatch
from commands.orders import CreateOrder, UpdateOrderItems
from models import Inventory, SaleOrder, StockMove
from models_finance import AccountMove
from tests.factories import make_customer, make_product, make_supplier


def _make_purchase(db, items, supplier_id):
    return dispatch(CreateOrder(
        order_type="purchase", account_id=1, operator="test",
        items=items, supplier_id=supplier_id,
        business_date=datetime(2026, 6, 18, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _make_sale(db, items, customer_id):
    return dispatch(CreateOrder(
        order_type="sale", account_id=1, operator="test",
        items=items, customer_id=customer_id,
        business_date=datetime(2026, 6, 18, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _pool(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()


def test_sale_items_empty_delete_writes_single_reversal_move(db):
    """items=[] 作废已过账销售单：单据保留为 cancelled，库存反向流水恰好一条，池只被冲一次"""
    product = make_product(db, 1, track_inventory=True,
                           purchase_price=Decimal("10"), sale_price=Decimal("20"))
    customer = make_customer(db, 1)
    supplier = make_supplier(db, 1)
    # 先备货 5 件 @10，再销售 2 件 @20（出库成本 10/件）
    _make_purchase(db, [
        {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 10, "tax_rate_l1": 0},
    ], supplier.id)
    sale = _make_sale(db, [
        {"product_id": product.id, "quantity_l1": 2, "unit_price_l1": 20, "tax_rate_l1": 0},
    ], customer.id)
    db.flush()
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (3, 30.00), \
        f"造数后池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    result = dispatch(UpdateOrderItems(
        order_type="sale", account_id=1, operator="test",
        order_id=sale.id, items=[],
    ), db)
    db.flush()
    assert result is None, "items=[] 语义是整单作废"
    kept = db.query(SaleOrder).filter(
        SaleOrder.id == sale.id).first()
    assert kept is not None, "已发生业务的销售单禁止硬删除，应保留并作废"
    assert kept.status == "cancelled"

    # 一次作废恰好一条反向流水（冲销由 sale_order.cancelled 事件统一驱动）
    reversals = db.query(StockMove).filter(
        StockMove.source_type == "sale_order_reversal",
        StockMove.source_id == sale.id,
    ).order_by(StockMove.id).all()
    assert len(reversals) == 1, (
        f"一次 items=[] 删除必须恰好一条反向流水: "
        f"实际 {len(reversals)} 条，时间序 "
        f"{[{'id': m.id, 'qty': str(m.quantity_l1), 'cost': str(m.total_cost_l2)} for m in reversals]}")
    # 凭证侧同样恰好一张冲红凭证
    reversal_moves = db.query(AccountMove).filter(
        AccountMove.source_type == "sale_order",
        AccountMove.source_id == sale.id,
        AccountMove.is_reversal == True,
    ).all()
    assert len(reversal_moves) == 1, \
        f"凭证侧冲红应恰好一张: 实际 {len(reversal_moves)} 张"
    # 池只被冲一次：3 → 5 件 / 30 → 50 元
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 50.00), \
        f"单次冲红后的池终值变化了: qty={pool.quantity_l4} value={pool.total_value_l4}"
