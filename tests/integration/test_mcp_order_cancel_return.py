"""MCP 侧补齐采购/销售的取消与退货（此前只有 HTTP 能做）。

判据落在「与 HTTP 同一个业务入口」上：四个工具只做入参转换与结果整形，业务写入
一律走 CancelOrder / ReturnOrder 命令（与 routers/purchases.py、routers/sales.py
同一个命令入口），不另写一套业务逻辑；会话、事务与写权限由 tool_dispatcher 提供。
"""
import uuid

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id
from models_finance import AccountMove, SaleReturn
from operation_result import EntityType


@pytest.fixture
def mcp(client, db):
    """选中默认账本，返回 (tools 模块, 集成层 db 会话)。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _key(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _supplier_id(tools, name):
    return tools.add_supplier({"name": name})["supplier"]["id"]


def _product_id(tools, sku, name="MCP取消退货验证商品"):
    return tools.add_product({
        "name": name, "sku": sku, "category": "商品", "unit": "个",
        "track_inventory": True,
    })["product"]["id"]


def _purchase_order_id(tools, supplier_id, product_id, quantity=10, prefix="mcp-cancel-purchase"):
    """无票采购入库：造一张已完成的采购单（原单状态 completed）。"""
    created = tools.create_no_invoice_purchase({
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": "100.00"}],
        "idempotency_key": _key(prefix),
    })
    return created["result"]["data"]["purchase_id"]


def _sale_order_id(tools, product_id, quantity=4, prefix="mcp-cancel-sale"):
    """无票销售：已完成出库但未收款；取消与退货只验证原单、凭证和库存。"""
    created = tools.create_no_invoice_sale({
        "business_date": "2026-06-02", "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "gross_unit_price": "113.00"}],
        "idempotency_key": _key(prefix),
    })
    return created["result"]["data"]["sale_id"]


def _inventory_quantity(db, product_id):
    row = db.query(models.Inventory).filter(
        models.Inventory.product_id == product_id).first()
    return None if row is None else row.quantity_l4


def _reversal_move(db, source_type, source_id):
    return db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == True,  # noqa: E712 — SQL 侧布尔判据
    ).order_by(AccountMove.id.desc()).first()


class Test工具契约登记:
    def test_四个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, ("cancel_purchase_order", "return_purchase_order",
                                        "cancel_sale_order", "return_sale_order"))
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

    def test_取消契约只接单据ID(self, mcp):
        tools, _ = mcp
        for name in ("cancel_purchase_order", "cancel_sale_order"):
            schema = next(t for t in tools.TOOL_TEMPLATES
                          if t["name"] == name)["inputSchema"]
            assert schema["required"] == ["order_id"]
            assert schema["additionalProperties"] is False

    def test_退货契约从后端模型派生且带嵌套defs(self, mcp):
        """items 是嵌套模型，$defs 不带出会让 $ref 悬空；采购退货没有红票字段。"""
        tools, _ = mcp
        purchase = next(t for t in tools.TOOL_TEMPLATES
                        if t["name"] == "return_purchase_order")["inputSchema"]
        sale = next(t for t in tools.TOOL_TEMPLATES
                    if t["name"] == "return_sale_order")["inputSchema"]

        assert set(purchase["required"]) == {"order_id", "return_date", "items"}
        assert set(sale["required"]) == {"order_id", "return_date", "items"}
        assert "$defs" in purchase and "$defs" in sale
        assert purchase["additionalProperties"] is False
        assert sale["additionalProperties"] is False
        assert "red_invoice_id" not in purchase["properties"]
        assert "red_invoice_id" in sale["properties"]


class Test采购取消:
    def test_取消后原单保留并生成冲红凭证(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP取消采购供应商")
        product_id = _product_id(tools, _key("MCP-CANCEL-P"))
        order_id = _purchase_order_id(tools, supplier_id, product_id, quantity=10)
        db.expire_all()
        assert _inventory_quantity(db, product_id) == 10

        result = tools.cancel_purchase_order({"order_id": order_id})
        assert result["ok"] is True
        assert result["order"]["id"] == order_id
        assert result["order"]["status"] == "cancelled"

        db.expire_all()
        # 原单保留（不物理删除）+ 状态置 cancelled
        order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == order_id).first()
        assert order is not None
        assert order.status == "cancelled"
        # 冲红凭证指向原凭证
        reversal = _reversal_move(db, EntityType.PURCHASE_ORDER.value, order_id)
        assert reversal is not None
        assert reversal.reversed_entry_id is not None
        # 库存按原入库数量退回
        assert _inventory_quantity(db, product_id) == 0

    def test_重复取消被拒且单号非法被拒(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP重复取消采购供应商")
        product_id = _product_id(tools, _key("MCP-CANCEL-P2"))
        order_id = _purchase_order_id(tools, supplier_id, product_id, quantity=2,
                                      prefix="mcp-cancel-twice")
        tools.cancel_purchase_order({"order_id": order_id})

        with pytest.raises(BusinessError) as caught:
            tools.cancel_purchase_order({"order_id": order_id})
        assert caught.value.code is ErrorCode.ORDER_INVALID_STATE

        with pytest.raises(BusinessError) as missing:
            tools.cancel_purchase_order({})
        assert missing.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING

        with pytest.raises(BusinessError) as bad:
            tools.cancel_purchase_order({"order_id": "1"})
        assert bad.value.code is ErrorCode.VALIDATION_ERROR


class Test采购退货:
    def test_多次部分退货且原单状态保留(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP采购退货供应商")
        product_id = _product_id(tools, _key("MCP-RET-P"))
        order_id = _purchase_order_id(tools, supplier_id, product_id, quantity=10,
                                      prefix="mcp-return-purchase")

        first = tools.return_purchase_order({
            "order_id": order_id, "return_date": "2026-06-05", "reason": "质量退货",
            "items": [{"product_id": product_id, "quantity": 4}],
        })
        assert first["ok"] is True
        assert first["order"]["status"] == "completed"  # 原单保留原状态
        assert first["returned_items"] == [{"product_id": product_id, "quantity": 4}]

        second = tools.return_purchase_order({
            "order_id": order_id, "return_date": "2026-06-06", "reason": "二次退货",
            "items": [{"product_id": product_id, "quantity": 6}],
        })
        assert second["ok"] is True
        assert second["order"]["status"] == "completed"

        db.expire_all()
        # 每次退货一张独立凭证（来源类型 purchase_return）
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PURCHASE_RETURN.value).all()
        assert len(moves) == 2
        assert _inventory_quantity(db, product_id) == 0

    def test_累计超过原单数量被拒(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP采购退货超限供应商")
        product_id = _product_id(tools, _key("MCP-RET-P2"))
        order_id = _purchase_order_id(tools, supplier_id, product_id, quantity=10,
                                      prefix="mcp-return-over")
        tools.return_purchase_order({
            "order_id": order_id, "return_date": "2026-06-05",
            "items": [{"product_id": product_id, "quantity": 6}],
        })
        with pytest.raises(BusinessError) as caught:
            tools.return_purchase_order({
                "order_id": order_id, "return_date": "2026-06-06",
                "items": [{"product_id": product_id, "quantity": 5}],
            })
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        db.expire_all()
        assert _inventory_quantity(db, product_id) == 4

    def test_缺退货明细与缺单号明确拒绝(self, mcp):
        tools, _ = mcp
        supplier_id = _supplier_id(tools, "MCP采购退货缺参供应商")
        product_id = _product_id(tools, _key("MCP-RET-P3"))
        order_id = _purchase_order_id(tools, supplier_id, product_id, quantity=5,
                                      prefix="mcp-return-missing")

        with pytest.raises(BusinessError) as no_items:
            tools.return_purchase_order({"order_id": order_id,
                                         "return_date": "2026-06-05"})
        assert no_items.value.code is ErrorCode.VALIDATION_ERROR

        with pytest.raises(BusinessError) as no_order:
            tools.return_purchase_order({"return_date": "2026-06-05",
                                         "items": [{"product_id": product_id,
                                                    "quantity": 1}]})
        assert no_order.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING


class Test销售取消:
    def test_取消后原单保留并生成冲红凭证(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP取消销售供应商")
        product_id = _product_id(tools, _key("MCP-CANCEL-S"))
        _purchase_order_id(tools, supplier_id, product_id, quantity=10,
                           prefix="mcp-cancel-sale-stock")
        order_id = _sale_order_id(tools, product_id, quantity=4)
        db.expire_all()
        assert _inventory_quantity(db, product_id) == 6

        result = tools.cancel_sale_order({"order_id": order_id})
        assert result["ok"] is True
        assert result["order"]["status"] == "cancelled"

        db.expire_all()
        order = db.query(models.SaleOrder).filter(
            models.SaleOrder.id == order_id).first()
        assert order is not None
        assert order.status == "cancelled"
        reversal = _reversal_move(db, EntityType.SALE_ORDER.value, order_id)
        assert reversal is not None
        assert reversal.reversed_entry_id is not None
        # 库存按原出库数量回补
        assert _inventory_quantity(db, product_id) == 10


class Test销售退货:
    def test_部分退货原单保留且红票待取得(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP销售退货供应商")
        product_id = _product_id(tools, _key("MCP-RET-S"))
        _purchase_order_id(tools, supplier_id, product_id, quantity=10,
                           prefix="mcp-return-sale-stock")
        order_id = _sale_order_id(tools, product_id, quantity=4, prefix="mcp-return-sale")

        result = tools.return_sale_order({
            "order_id": order_id, "return_date": "2026-06-08", "reason": "客户退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        })
        assert result["ok"] is True
        assert result["order"]["status"] == "completed"  # 原单保留原状态
        # 没传红票：税额是预计数，不能当成已开红票
        assert result["return_tax_info"]["red_invoice_pending"] is True
        assert result["return_tax_info"]["tax_source"] == "estimated"

        db.expire_all()
        assert db.query(SaleReturn).filter(
            SaleReturn.original_order_id == order_id).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.SALE_RETURN.value).count() == 1
        # 库存按退货数量回补
        assert _inventory_quantity(db, product_id) == 7
