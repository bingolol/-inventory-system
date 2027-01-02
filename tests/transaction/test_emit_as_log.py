"""方案 1.1 验证测试：Emit-as-Log 单一写入点

直接 dispatch 命令（绕过 HTTP 中间件），验证：
1. 每个写操作恰好产生 1 条 OperationLog（历史双写 bug 已修复）
2. operator 正确传播到日志
3. log_detail 携带业务上下文（商品数/总价等）

使用独立 transaction 临时库、真实登录选账及发票驱动父子命令；物理观察与正式事务一致。
"""
import pytest
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from commands.base import dispatch
from commands.orders import CreateInvoice, CancelOrder, DeleteOrder
from models import OperationLog, PurchaseOrder, SaleOrder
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


def _create_invoiced_order(db, *, order_type, operator, quantity, unit_price, tax_rate):
    """发票是真实父命令；从该票实际关联ID读取本次生成的订单，不能只伪造票号。"""
    sale = order_type == "sale"
    product = make_product(db, 1, track_inventory=False)
    partner = make_customer(db, 1) if sale else make_supplier(db, 1)
    db.flush()
    before = _max_log_id(db)
    net = (unit_price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    tax = (net * tax_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gross = net + tax
    invoice = dispatch(CreateInvoice(
        account_id=1, operator=operator, invoice_no=f"INV-EMIT-{uuid4().hex}",
        direction="out" if sale else "in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=tax_rate, amount_without_tax=net, tax_amount=tax, amount_with_tax=gross,
        counterparty_name=partner.name, partner_id=partner.id,
        seller_name="合成测试企业" if sale else partner.name,
        buyer_name=partner.name if sale else "合成测试企业",
        issue_date="2026-06-29", business_date="2026-06-29",
        items=[{"product_id": product.id, "quantity": quantity, "unit_price": unit_price,
                "tax_rate": tax_rate, "tax_amount": tax, "amount_with_tax": gross}],
        sale_order_action="auto_create" if sale else None,
        purchase_order_action=None if sale else "auto_create",
        payment_method="company", purpose=None if sale else "resale",
    ), db)
    model = SaleOrder if sale else PurchaseOrder
    entity_type = "sale_order" if sale else "purchase_order"
    assert invoice.account_id == 1 and invoice.related_order_type == entity_type
    order = db.query(model).filter_by(account_id=1, id=invoice.related_order_id,
                                      source_invoice_id=invoice.id).one()
    assert order.auto_generated_from == invoice.invoice_no
    assert order.status == "completed"
    assert order.total_price_l1 == gross and order.tax_amount_l1 == tax
    return before, order


@pytest.mark.usefixtures("signed_transaction_ledger")
class TestEmitAsLogSingleWrite:
    """每个写操作应恰好写 1 条 OperationLog（Emit-as-Log 单一写入点）"""

    @staticmethod
    def _create_sale(db):
        # 2 件实价税合计 40.00，票面不含税 39.60、税额 0.40。
        before, order = _create_invoiced_order(
            db, order_type="sale", operator="ai", quantity=2,
            unit_price=Decimal("19.80"), tax_rate=Decimal("0.01"),
        )
        return before, order, "sale_order", "ai", ["自动生成销售单", "价税合计=40.00"]

    @staticmethod
    def _create_purchase(db):
        before, order = _create_invoiced_order(
            db, order_type="purchase", operator="user", quantity=3,
            unit_price=Decimal("10"), tax_rate=Decimal("0.13"),
        )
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
        _before_create, order = _create_invoiced_order(
            db, order_type="sale", operator="ai", quantity=1,
            unit_price=Decimal("9.90"), tax_rate=Decimal("0.01"),
        )
        before = _max_log_id(db)

        dispatch(CancelOrder(order_type="sale", account_id=1, operator="ai", order_id=order.id), db)

        logs = _logs_since(db, before, "sale_order", order.id)
        assert len(logs) == 1, f"取消销售单应恰好 1 条日志，实际 {len(logs)} 条: {[l.detail for l in logs]}"
        assert logs[0].operation == "update"
        assert logs[0].operator == "ai"
        assert "取消销售单" in logs[0].detail

    def test_delete_posted_purchase_is_blocked_without_log(self, db):
        """已入账采购单硬删除 → 拒绝，且不写删除日志（审计轨迹保留）"""
        _before_create, order = _create_invoiced_order(
            db, order_type="purchase", operator="user", quantity=1,
            unit_price=Decimal("10"), tax_rate=Decimal("0.13"),
        )
        before = _max_log_id(db)

        from errors import BusinessError
        with pytest.raises(BusinessError) as excinfo:
            dispatch(DeleteOrder(order_type="purchase", account_id=1, operator="user", order_id=order.id), db)
        assert excinfo.value.code == "ORDER_HAS_BUSINESS_RECORDS"

        logs = _logs_since(db, before, "purchase_order", order.id)
        assert logs == [], f"被拒绝的硬删除不应写日志，实际 {[l.detail for l in logs]}"
        assert db.get(PurchaseOrder, order.id) is not None
        assert db.get(PurchaseOrder, order.id).source_invoice_id == order.source_invoice_id
