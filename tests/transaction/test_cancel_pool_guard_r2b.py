"""采购单删除须核验库存，禁止删除时同时改写商品行。"""
import pytest
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from commands.base import dispatch
from commands.orders import CancelOrder, CreateInvoice, UpdateOrderItems
from errors import BusinessError, ErrorCode
from models import Inventory, PurchaseOrder, SaleOrder, StockMove, Supplier
from tests.factories import make_customer, make_product, make_supplier


def _invoice_lines(items):
    assert all(Decimal(str(row["tax_rate_l1"])) == 0 for row in items)
    return [{"product_id": row["product_id"], "quantity": row["quantity_l1"],
             "unit_price": str(row["unit_price_l1"]), "tax_rate": "0"} for row in items]


def _make_purchase(db, items, supplier_id):
    supplier = db.query(Supplier).filter_by(id=supplier_id, account_id=1).one()
    total = sum((Decimal(str(row["unit_price_l1"])) * row["quantity_l1"] for row in items), Decimal("0"))
    day = datetime(2026, 6, 18, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-pool-P-{uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=supplier.name, seller_name=supplier.name,
        buyer_name="合成测试企业", partner_id=supplier.id,
        issue_date=day, business_date=day, items=_invoice_lines(items),
        purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    return db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        supplier_id=supplier_id).one()


def _make_sale(db, items):
    customer = make_customer(db, 1)
    total = sum((Decimal(str(row["unit_price_l1"])) * row["quantity_l1"] for row in items), Decimal("0"))
    day = datetime(2026, 6, 20, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-pool-S-{uuid4().hex}",
        direction="out", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=customer.name, seller_name="合成测试企业",
        buyer_name=customer.name, partner_id=customer.id,
        issue_date=day, business_date=day, items=_invoice_lines(items),
        sale_order_action="auto_create", payment_method=None,
    ), db)
    return db.query(SaleOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        customer_id=customer.id).one()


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
        # 有实际原票和入账凭证的订单，非空明细修改先被更严格的草稿锁拒绝。
        assert exc.value.code == ErrorCode.ORDER_NOT_EDITABLE, exc.value.data
        db.rollback()
        assert db.get(PurchaseOrder, purchase_a.id).status == "completed"
        assert db.query(StockMove).filter_by(
            source_type="purchase_order_reversal", source_id=purchase_a.id).count() == 0
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 30.00)

        # 正式单独取消仍必须通过原成本池守卫，保留旧缺陷的精确错误码。
        with pytest.raises(BusinessError) as exc:
            dispatch(CancelOrder(
                order_type="purchase", account_id=1, operator="user", order_id=purchase_a.id,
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
        # 已入账有票订单的非空明细先由正式草稿锁拒绝。
        assert exc.value.code == ErrorCode.ORDER_NOT_EDITABLE, exc.value.data
        db.rollback()
        assert db.get(PurchaseOrder, purchase_a.id).status == "completed"
        assert db.query(StockMove).filter_by(
            source_type="purchase_order_reversal", source_id=purchase_a.id).count() == 0
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 50.00)

        # 空明细是保留的整单作废入口；同时夹带字段修改必须明确拒绝。
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(
                order_type="purchase", account_id=1, operator="user",
                order_id=purchase_a.id, items=[], status="cancelled", notes="同时修改备注",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE
        db.rollback()
        assert db.get(PurchaseOrder, purchase_a.id).status == "completed"
        assert db.query(StockMove).filter_by(
            source_type="purchase_order_reversal", source_id=purchase_a.id).count() == 0
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, 50.00)
        order = dispatch(CancelOrder(
            order_type="purchase", account_id=1, operator="user", order_id=purchase_a.id,
        ), db)
        db.flush()
        assert order.status == "cancelled"
        pool = _pool(db, product.id)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, 0.00)
