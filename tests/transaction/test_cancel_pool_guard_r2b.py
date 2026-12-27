"""采购单删除须核验库存，禁止删除时同时改写商品行。"""
import pytest
from datetime import datetime
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from commands.base import dispatch
from commands.orders import CancelOrder, CreateOrder, UpdateOrderItems
from errors import BusinessError, ErrorCode
from models import Inventory, PurchaseOrder, StockMove
from tests.factories import make_product, make_supplier


def _make_purchase(db, items, supplier_id):
    """夹具建采购单：与发票驱动路径同参（auto_generated_from），无行税额。"""
    return dispatch(CreateOrder(
        order_type="purchase", account_id=1, operator="user",
        items=items, supplier_id=supplier_id,
        business_date=datetime(2026, 6, 18, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _make_sale(db, items):
    """夹具建销售单：消耗库存池（移动加权出库）。"""
    return dispatch(CreateOrder(
        order_type="sale", account_id=1, operator="user",
        items=items, customer_id=None,
        business_date=datetime(2026, 6, 20, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _pool(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()


class TestCancelShapeReversalGuard:
    """取消形态的冲回（items+status=cancelled）必须过池守卫"""

    def _seed_pool_consumed(self, db):
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        purchase_a = _make_purchase(db, [
            {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 10, "tax_rate_l1": 0},
        ], supplier.id)
        _make_purchase(db, [
            {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 2, "tax_rate_l1": 0},
        ], supplier.id)
        _make_sale(db, [
            {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 6, "tax_rate_l1": 0},
        ])
        db.flush()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 30.00), \
            f"造数后池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"
        # 造数落库：守卫拒绝后的 db.rollback() 只回滚失败的那次写操作
        db.commit()
        return product, purchase_a

    def test_items_with_cancel_status_rejected_and_rolls_back(self, db):
        """明细+改状态取消：池不足时拒绝（修复前按 0 成本冲回把池冲成负数）"""
        product, purchase_a = self._seed_pool_consumed(db)

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(
                order_type="purchase", account_id=1, operator="user",
                order_id=purchase_a.id,
                items=[{"product_id": product.id, "quantity_l1": 5,
                        "unit_price_l1": 10, "tax_rate_l1": 0}],
                status="cancelled",
            ), db)
        assert exc.value.code == ErrorCode.PURCHASE_CANCEL_COST_POOL_INSUFFICIENT, \
            exc.value.data

        # 回滚钉子：状态不变、无冲红流水、池未被改写
        db.rollback()
        order = db.query(PurchaseOrder).filter(PurchaseOrder.id == purchase_a.id).one()
        assert order.status == "completed"
        assert db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == purchase_a.id,
        ).count() == 0
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 30.00)

    def test_pool_sufficient_allows_only_pure_cancel(self, db):
        """库存充足时允许单独删除，明细混改仍被拒绝。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        supplier = make_supplier(db, 1)
        purchase_a = _make_purchase(db, [
            {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 10, "tax_rate_l1": 0},
        ], supplier.id)
        db.flush()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 50.00)

        db.commit()
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(
                order_type="purchase", account_id=1, operator="user",
                order_id=purchase_a.id,
                items=[{"product_id": product.id, "quantity_l1": 5,
                        "unit_price_l1": 10, "tax_rate_l1": 0}],
                status="cancelled",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE
        db.rollback()
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 50.00)
        order = dispatch(CancelOrder(
            order_type="purchase", account_id=1, operator="user", order_id=purchase_a.id,
        ), db)
        db.flush()
        assert order.status == "cancelled"
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, 0.00)
