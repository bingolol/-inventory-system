"""采购全流程事务测试 — 覆盖命令层的所有场景（API 层权威测试见 integration/test_purchases_router.py）"""
import pytest
from decimal import Decimal
from uuid import uuid4

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")


from commands.base import dispatch
from commands.orders import (
    CreateInvoice, CancelOrder, DeleteOrder,
    UpdateOrderItems, UpdateOrderFields,
)
from errors import BusinessError
from models import PurchaseOrder, StockMove, Supplier
from tests.factories import make_product, make_supplier


def make_purchase_order(db, items, supplier_id=None, operator="user"):
    """通过真实发票及自动采购父子契约创建测试订单。"""
    if supplier_id is None:
        supplier_id = make_supplier(db, 1).id
    supplier = db.get(Supplier, supplier_id)
    assert supplier is not None
    lines = [{"product_id": item["product_id"], "quantity": item["quantity_l1"],
              "unit_price": str(item["unit_price_l1"]), "tax_rate": str(item["tax_rate_l1"])}
             for item in items]
    amount = sum((Decimal(str(row["unit_price"])) * row["quantity"] for row in lines), Decimal("0"))
    tax = sum((Decimal(str(row["unit_price"])) * row["quantity"] * Decimal(str(row["tax_rate"]))
               for row in lines), Decimal("0")).quantize(Decimal("0.01"))
    invoice = dispatch(CreateInvoice(
        account_id=1, operator=operator, invoice_no=f"INV-PUR-{uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal(str(lines[0]["tax_rate"])) if lines else Decimal("0"),
        amount_without_tax=amount, tax_amount=tax, amount_with_tax=amount + tax,
        counterparty_name=supplier.name, seller_name=supplier.name, buyer_name="合成测试企业",
        partner_id=supplier_id, issue_date="2026-06-18", business_date="2026-06-18",
        items=lines, purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    return db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id).one()


class Test创建采购单:
    """创建采购单 — 成功路径与错误路径"""

    def test_empty_items(self, db):
        with pytest.raises(BusinessError, match="商品|明细|订单"):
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
        assert order.total_price_l1 == Decimal("56.50")  # 含 6.50 元票面税额
        assert order.status == "completed"
        moves = db.query(StockMove).filter(StockMove.source_id == order.id).all()
        assert len(moves) > 0


class Test订单不存在统一拒绝:
    """四条采购单命令入口：订单不存在时都报 ORDER_NOT_FOUND。

    四个入口（取消/删除/改明细/改字段）各自实现「找不到单就拒」，
    断言正则与语义完全一致，差异只有调哪个命令、传什么 kwargs。
    """

    @pytest.mark.parametrize("command_cls, extra_kwargs", [
        pytest.param(CancelOrder, {}, id="取消"),
        pytest.param(DeleteOrder, {}, id="删除"),
        pytest.param(UpdateOrderItems, {"items": []}, id="改明细"),
        pytest.param(UpdateOrderFields, {"notes": "test"}, id="改字段"),
    ])
    def test_not_found_rejected(self, db, command_cls, extra_kwargs):
        with pytest.raises(BusinessError, match="ORDER_NOT_FOUND|不存在"):
            dispatch(command_cls(order_type="purchase", account_id=1,
                                 operator="user", order_id=99999,
                                 **extra_kwargs), db)


class Test取消采购单:
    """取消采购单 — 成功与错误路径"""

    def test_cancel_already_cancelled(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)
        with pytest.raises(BusinessError):
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)

    def test_cancel_success(self, db):
        p = make_product(db, 1, track_inventory=False, purchase_price=Decimal("10"))
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 3, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        result = dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)
        assert result.status == "cancelled"


class Test删除采购单:
    """删除采购单 — 已发生业务的单据禁止硬删除"""

    def test_delete_posted_order_is_blocked(self, db):
        """创建即完成并入账，已有库存/凭证，硬删除必须被拒绝并引导改作废"""
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        with pytest.raises(BusinessError) as excinfo:
            dispatch(DeleteOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)
        assert excinfo.value.code == "ORDER_HAS_BUSINESS_RECORDS"
        assert db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).first() is not None


class Test更新采购单:
    """更新采购单 — 商品变更与字段变更"""

    def test_posted_order_rejects_duplicate_item_update(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        dupe_items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13},
                      {"product_id": p.id, "quantity_l1": 2, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="user", order_id=order.id, items=dupe_items), db)
        assert exc.value.code == "ORDER_NOT_EDITABLE"
        db.expire_all()
        assert len(order.items) == 1 and order.items[0].quantity_l1 == 1

    def test_update_to_empty_voids_order(self, db):
        """清空明细走正式取消，原单保留，不硬删除。"""
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        result = dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="user", order_id=order.id, items=[]), db)
        assert result is None
        kept = db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).first()
        assert kept is not None, "已发生业务的采购单禁止硬删除"
        assert kept.status == "cancelled"

    def test_posted_lines_locked(self, db):
        p1 = make_product(db, 1, track_inventory=False, purchase_price=Decimal("10"))
        p2 = make_product(db, 1, track_inventory=False, purchase_price=Decimal("20"))
        s = make_supplier(db, 1)
        items = [{"product_id": p1.id, "quantity_l1": 2, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        new_items = [{"product_id": p2.id, "quantity_l1": 3, "unit_price_l1": 20, "tax_rate_l1": 0.13}]
        db.commit()
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(order_type="purchase", account_id=1, operator="user",
                                      order_id=order.id, items=new_items), db)
        assert exc.value.code == "ORDER_NOT_EDITABLE"
        db.expire_all()
        assert len(order.items) == 1 and order.items[0].product_id == p1.id
        assert order.items[0].quantity_l1 == 2

    def test_update_fields(self, db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        items = [{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}]
        order = make_purchase_order(db, items, supplier_id=s.id)
        db.commit()
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(order_type="purchase", account_id=1,
                                       operator="user", order_id=order.id, notes="更新备注"), db)
        assert exc.value.code == "ORDER_NOT_EDITABLE"
        db.expire_all()
        assert order.notes != "更新备注"
        assert order.payment_status == "unpaid"
