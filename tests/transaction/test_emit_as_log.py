"""方案 1.1 验证测试：Emit-as-Log 单一写入点

直接 dispatch 命令（绕过 HTTP 中间件），验证：
1. 每个写操作恰好产生 1 条 OperationLog（历史双写 bug 已修复）
2. operator 正确传播到日志
3. log_detail 携带业务上下文（商品数/总价等）

使用 transaction 临时 DB（普通 session，无 ORM 写守卫）。
"""
import pytest
from datetime import datetime
from decimal import Decimal
from commands.base import dispatch
from commands.orders import CreateOrder, CancelOrder, DeleteOrder
from models import OperationLog
from tests.factories import make_product, make_customer, make_supplier

import handlers  # noqa: F401  注册事件订阅者（emit → handler 写日志）


def _max_log_id(db):
    row = db.query(OperationLog).order_by(OperationLog.id.desc()).first()
    return row.id if row else 0


def _logs_since(db, since_id, entity_type, entity_id):
    return db.query(OperationLog).filter(
        OperationLog.id > since_id,
        OperationLog.entity_type == entity_type,
        OperationLog.entity_id == entity_id,
    ).order_by(OperationLog.id.asc()).all()


def _assert_exactly_one_create_log(db, since_id, entity_type, entity_id,
                                   operator, detail_fragments):
    """建单必须恰好写 1 条 create 日志，操作人与文案片段都对。

    销售单与采购单的建单入参差异大（customer/supplier、deduct_inventory、
    inventory_account_code），不适合并成参数表；但断言部分完全同形，抽到这里。
    """
    logs = _logs_since(db, since_id, entity_type, entity_id)
    assert len(logs) == 1, (
        f"创建 {entity_type} 应恰好 1 条日志（Emit-as-Log），"
        f"实际 {len(logs)} 条: {[l.detail for l in logs]}")
    assert logs[0].operation == "create"
    assert logs[0].operator == operator
    for fragment in detail_fragments:
        assert fragment in logs[0].detail, (
            f"日志详情应含 {fragment!r}，实际 {logs[0].detail!r}")


@pytest.mark.usefixtures("bootstrap_db")
class TestEmitAsLogSingleWrite:
    """每个写操作应恰好写 1 条 OperationLog（Emit-as-Log 单一写入点）"""

    @staticmethod
    def _create_sale(db):
        p = make_product(db, 1, track_inventory=False)
        c = make_customer(db, 1)
        db.flush()
        before = _max_log_id(db)
        order = dispatch(CreateOrder(order_type="sale",
            account_id=1, operator="ai",
            customer_id=c.id, deduct_inventory=False,
            payment_status="unpaid", business_date=datetime(2026,6,29,10,0,0),
            items=[{"product_id": p.id, "quantity_l1": 2,
                    "unit_price_l1": 20, "tax_rate_l1": Decimal("0.01")}],
            auto_generated_from="INV-FIXTURE",
        has_invoice=True, payment_method='company'), db)
        return before, order, "sale_order", "ai", ["自动生成销售单", "价税合计=40.00"]

    @staticmethod
    def _create_purchase(db):
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        db.flush()
        before = _max_log_id(db)
        order = dispatch(CreateOrder(order_type="purchase",
            account_id=1, operator="user",
            supplier_id=s.id, business_date=datetime(2026,6,29,10,0,0),
            items=[{"product_id": p.id, "quantity_l1": 3,
                    "unit_price_l1": 10, "tax_rate_l1": 0.13}],
            auto_generated_from="INV-FIXTURE",
            inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True, payment_method='company',
        payment_status='unpaid'), db)
        return before, order, "purchase_order", "user", ["自动生成采购单"]

    @pytest.mark.parametrize("build", [
        pytest.param(_create_sale.__func__, id="销售单"),
        pytest.param(_create_purchase.__func__, id="采购单"),
    ])
    def test_create_order_exactly_one_log(self, db, build):
        """创建单据 → 恰好 1 条日志，operator/detail 正确，订单本身落库。

        销售与采购走同一个 Emit-as-Log 写入点，只换单据类型与往来方；
        合并后两类都同时断「日志恰好一条」与「订单已落库」。
        """
        before, order, source_type, operator, fragments = build(db)

        _assert_exactly_one_create_log(
            db, before, source_type, order.id, operator=operator,
            detail_fragments=fragments)
        # 直接断言：订单本身必须落库（helper 只管日志）
        assert order.id is not None
        assert db.get(type(order), order.id) is not None

    def test_cancel_sale_exactly_one_log(self, db):
        """取消销售单 → 恰好 1 条日志，operation=update"""
        p = make_product(db, 1, track_inventory=False)
        c = make_customer(db, 1)
        db.flush()
        order = dispatch(CreateOrder(order_type="sale", 
            account_id=1, operator="ai",
            customer_id=c.id, deduct_inventory=False,
            payment_status="unpaid", business_date=datetime(2026,6,29,10,0,0),
            items=[{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": Decimal("0.01")}],
            auto_generated_from="INV-FIXTURE",
        has_invoice=True, payment_method='company'), db)
        before = _max_log_id(db)

        dispatch(CancelOrder(order_type="sale", account_id=1, operator="ai", order_id=order.id), db)

        logs = _logs_since(db, before, "sale_order", order.id)
        assert len(logs) == 1, f"取消销售单应恰好 1 条日志，实际 {len(logs)} 条: {[l.detail for l in logs]}"
        assert logs[0].operation == "update"
        assert "取消销售单" in logs[0].detail

    def test_delete_posted_purchase_is_blocked_without_log(self, db):
        """已入账采购单硬删除 → 拒绝，且不写删除日志（审计轨迹保留）"""
        p = make_product(db, 1, track_inventory=False)
        s = make_supplier(db, 1)
        db.flush()
        order = dispatch(CreateOrder(order_type="purchase", 
            account_id=1, operator="user",
            supplier_id=s.id, business_date=datetime(2026,6,29,10,0,0),
            items=[{"product_id": p.id, "quantity_l1": 1, "unit_price_l1": 10, "tax_rate_l1": 0.13}],
            auto_generated_from="INV-FIXTURE",
            inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True, payment_method='company', payment_status='unpaid'), db)
        before = _max_log_id(db)

        from errors import BusinessError
        with pytest.raises(BusinessError) as excinfo:
            dispatch(DeleteOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)
        assert excinfo.value.code == "ORDER_HAS_BUSINESS_RECORDS"

        logs = _logs_since(db, before, "purchase_order", order.id)
        assert logs == [], f"被拒绝的硬删除不应写日志，实际 {[l.detail for l in logs]}"
