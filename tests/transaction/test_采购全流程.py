"""采购全流程事务测试 — 覆盖命令层的所有场景（API 层权威测试见 integration/test_purchases_router.py）"""
import pytest
from datetime import datetime
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("bootstrap_db")


from commands.base import dispatch
from commands.orders import (
    CreateOrder, CancelOrder, DeleteOrder,
    UpdateOrderItems, UpdateOrderFields,
)
from errors import BusinessError
from models import PurchaseOrder, StockMove
from tests.factories import make_product, make_supplier


def make_purchase_order(db, items, supplier_id=None, operator="test"):
    """fixture 建单：与发票驱动路径同参（auto_generated_from），订单层校验照常生效。

    生产上订单只能由发票（CreateInvoice auto_create）创建，直接 CreateOrder 会被
    架构门禁拦截；本助手只用于给命令层测试提供既存订单，不绕过任何业务校验。
    """
    return dispatch(CreateOrder(
        order_type="purchase", account_id=1, operator=operator,
        items=items, supplier_id=supplier_id,
        business_date=datetime(2026, 6, 18, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        inventory_account_code="1405",
    deduct_inventory=True, has_invoice=True, payment_method='company', payment_status='unpaid'), db)


class Test创建采购单:
    """创建采购单 — 成功路径与错误路径"""

    def test_empty_items(self, db):
        with pytest.raises(BusinessError, match="ORDER_EMPTY_ITEMS|采购单"):
            make_purchase_order(db, [])

    def test_duplicate_products(self, db):
        p = make_product(db, 1, track_inventory=False)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13},
                 {"product_id": p.id, "quantity_l1": 2, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        with pytest.raises(BusinessError, match="ORDER_DUPLICATE_PRODUCT|重复"):
            make_purchase_order(db, items)

    def test_product_not_found(self, db):
        items = [{"product_id": 99999, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        with pytest.raises(BusinessError, match="PRODUCT_NOT_FOUND|不存在"):
            make_purchase_order(db, items)

    def test_create_success(self, db):
        p = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 5, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        assert order.total_price_l1 == Decimal("50.00")
        assert order.status == "completed"
        moves = db.query(StockMove).filter(StockMove.source_id == order.id).all()
        assert len(moves) > 0


class Test取消采购单:
    """取消采购单 — 成功与错误路径"""

    def test_cancel_not_found(self, db):
        with pytest.raises(BusinessError, match="ORDER_NOT_FOUND|不存在"):
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="test", order_id=99999), db)

    def test_cancel_already_cancelled(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        dispatch(CancelOrder(order_type="purchase", account_id=1, operator="test", order_id=order.id), db)
        with pytest.raises(BusinessError):
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="test", order_id=order.id), db)

    def test_cancel_success(self, db):
        p = make_product(db, 1, track_inventory=False, purchase_price=Decimal("10"))
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 3, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        result = dispatch(CancelOrder(order_type="purchase", account_id=1, operator="test", order_id=order.id), db)
        assert result.status == "cancelled"


class Test删除采购单:
    """删除采购单 — 已发生业务的单据禁止硬删除"""

    def test_delete_not_found(self, db):
        with pytest.raises(BusinessError, match="ORDER_NOT_FOUND|不存在"):
            dispatch(DeleteOrder(order_type="purchase", account_id=1, operator="test", order_id=99999), db)

    def test_delete_posted_order_is_blocked(self, db):
        """创建即完成并入账，已有库存/凭证，硬删除必须被拒绝并引导改作废"""
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        with pytest.raises(BusinessError) as excinfo:
            dispatch(DeleteOrder(order_type="purchase", account_id=1, operator="test", order_id=order.id), db)
        assert excinfo.value.code == "ORDER_HAS_BUSINESS_RECORDS"
        assert db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).first() is not None


class Test更新采购单:
    """更新采购单 — 商品变更与字段变更"""

    def test_update_not_found(self, db):
        with pytest.raises(BusinessError, match="ORDER_NOT_FOUND|不存在"):
            dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="test", order_id=99999, items=[]), db)
        with pytest.raises(BusinessError, match="ORDER_NOT_FOUND|不存在"):
            dispatch(UpdateOrderFields(order_type="purchase", account_id=1, operator="test", order_id=99999, notes="test"), db)

    def test_update_duplicate_products(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        dupe_items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13},
                      {"product_id": p.id, "quantity_l1": 2, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        with pytest.raises(BusinessError, match="ORDER_DUPLICATE_PRODUCT|重复"):
            dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="test", order_id=order.id, items=dupe_items), db)

    def test_update_to_empty_voids_order(self, db):
        """items=[] 语义是整单作废：单据保留、状态 cancelled，不硬删除"""
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        result = dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="test", order_id=order.id, items=[]), db)
        assert result is None
        kept = db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).first()
        assert kept is not None, "已发生业务的采购单禁止硬删除"
        assert kept.status == "cancelled"

    def test_update_success(self, db):
        p1 = make_product(db, 1, track_inventory=False, purchase_price=Decimal("10"))
        p2 = make_product(db, 1, track_inventory=False, purchase_price=Decimal("20"))
        s = make_supplier(db, 1)
        items = [{"product_id": p1.id, "quantity_l1": 2, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        new_items = [{"product_id": p2.id, "quantity_l1": 3, "unit_price_l1": 20, "tax_rate_l1": 0.13}]
        result = dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="test", order_id=order.id, items=new_items), db)
        assert result is not None
        assert result.total_price_l1 == Decimal("60.00")
        assert len(result.items) == 1
        assert result.items[0].product_id == p2.id

    def test_update_fields(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        result = dispatch(UpdateOrderFields(order_type="purchase", 
            account_id=1, operator="test", order_id=order.id,
            notes="更新备注",
        ), db)
        assert result.notes == "更新备注"
        assert result.payment_status == "unpaid"
