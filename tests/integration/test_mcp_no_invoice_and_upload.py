"""MCP 侧补齐三条此前只有 HTTP 能做的能力：收件原件上传、无票采购、无票销售。

判据落在「与 HTTP 同一个业务入口」上：三个工具只做入参转换与结果整形，业务写入
分别走 CreateInvoiceIntake + ExtractInvoiceIntake、CreateNoInvoicePurchase、
CreateNoInvoiceSale，不另写一套业务逻辑；会话、事务与写权限由 tool_dispatcher 提供。
"""
import uuid

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id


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


def _supplier_id(tools, name):
    return tools.add_supplier({"name": name})["supplier"]["id"]


def _product_id(tools, sku, *, track_inventory=True, name="MCP无票验证商品"):
    return tools.add_product({
        "name": name, "sku": sku,
        "category": "商品" if track_inventory else "服务",
        "unit": "个" if track_inventory else "次",
        "track_inventory": track_inventory,
    })["product"]["id"]


def _key(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class Test工具契约登记:
    def test_三个工具同时登记在模板与处理器里(self, mcp):
        """缺任一处就不会被 tools/list 暴露。"""
        tools, _ = mcp
        missing = assert_tools_registered(tools, ("upload_invoice_intake", "create_no_invoice_purchase",
                                        "create_no_invoice_sale"))
        assert not missing['missing_templates'] and not missing['missing_handlers'], missing

    def test_无票契约从后端模型派生且合法值取真相源(self, mcp):
        """合法值不许在工具里另抄一份；嵌套 $defs 不带出会让 items 的 $ref 悬空。"""
        tools, _ = mcp
        from enums import (PAYMENT_METHOD_VALUES, PAYMENT_STATUS_VALUES,
                           PURCHASE_PURPOSE_VALUES)

        purchase = next(t for t in tools.TOOL_TEMPLATES
                        if t["name"] == "create_no_invoice_purchase")
        schema = purchase["inputSchema"]
        assert schema["properties"]["payment_method"]["enum"] == list(PAYMENT_METHOD_VALUES)
        assert schema["properties"]["payment_status"]["enum"] == list(PAYMENT_STATUS_VALUES)
        assert schema["properties"]["purpose"]["enum"] == list(PURCHASE_PURPOSE_VALUES)
        assert "$defs" in schema
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {
            "supplier_id", "business_date", "payment_method", "payment_status",
            "purpose", "items", "idempotency_key"}

    def test_上传契约只接本机路径(self, mcp):
        """不要求助手传 multipart。"""
        tools, _ = mcp
        upload = next(t for t in tools.TOOL_TEMPLATES
                      if t["name"] == "upload_invoice_intake")
        schema = upload["inputSchema"]
        assert schema["required"] == ["file_path"]
        assert schema["additionalProperties"] is False


class Test无票采购:
    def test_入账并同键重放不重复入库(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP无票采购供应商")
        product_id = _product_id(tools, _key("MCP-NI-P"))
        arguments = {
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
            "idempotency_key": _key("mcp-purchase"),
        }
        invoices_before = db.query(models.Invoice).count()
        orders_before = db.query(models.PurchaseOrder).count()

        first = tools.create_no_invoice_purchase(arguments)
        assert first["ok"] is True
        data = first["result"]["data"]
        assert data["source_type"] == "no_invoice"
        assert data["idempotent_replay"] is False
        assert str(data["tax_amount"]) == "0.0"

        replay = tools.create_no_invoice_purchase(arguments)
        assert replay["result"]["data"]["purchase_id"] == data["purchase_id"]
        assert replay["result"]["data"]["idempotent_replay"] is True

        assert db.query(models.PurchaseOrder).count() == orders_before + 1
        # 无票采购不生成发票
        assert db.query(models.Invoice).count() == invoices_before

    def test_预演只回显参数与会计影响不落单(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP无票预演供应商")
        product_id = _product_id(tools, _key("MCP-NI-DRY"))
        orders_before = db.query(models.PurchaseOrder).count()

        result = tools.create_no_invoice_purchase({
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "10.00"}],
            "idempotency_key": _key("mcp-purchase-dry"), "dry_run": True,
        })

        assert result["dry_run"] is True
        assert result["request"]["supplier_id"] == supplier_id
        assert "进项税" in result["accounting_hint"]
        assert db.query(models.PurchaseOrder).count() == orders_before

    def test_被拒的录入留痕且不落单(self, mcp):
        """服务类商品走无票采购被拒：拒绝记录单独提交，业务数据一行不落。"""
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP无票采购拒绝供应商")
        service_id = _product_id(tools, _key("MCP-NI-SVC"), track_inventory=False,
                                 name="MCP无票验证服务")
        logs_before = db.query(models.OperationLog).count()
        orders_before = db.query(models.PurchaseOrder).count()

        with pytest.raises(BusinessError) as caught:
            tools.create_no_invoice_purchase({
                "supplier_id": supplier_id, "business_date": "2026-06-01",
                "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
                "items": [{"product_id": service_id, "quantity": 1, "unit_price": "50.00"}],
                "idempotency_key": _key("mcp-purchase-rejected"),
            })
        assert caught.value.code is ErrorCode.VALIDATION_ERROR

        rows = db.query(models.OperationLog).order_by(
            models.OperationLog.id.asc()).offset(logs_before).all()
        assert [row.operation for row in rows] == ["failed"]
        assert {row.operator for row in rows} == {"ai"}
        assert db.query(models.PurchaseOrder).count() == orders_before


class Test无票销售:
    def test_入库后销售并同键重放不重复出库(self, mcp):
        tools, db = mcp
        supplier_id = _supplier_id(tools, "MCP无票销售供应商")
        product_id = _product_id(tools, _key("MCP-NI-S"))
        tools.create_no_invoice_purchase({
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
            "idempotency_key": _key("mcp-sale-stock"),
        })
        orders_before = db.query(models.SaleOrder).count()
        arguments = {
            "business_date": "2026-06-02", "payment_status": "paid",
            "items": [{"product_id": product_id, "quantity": 4,
                       "gross_unit_price": "113.00"}],
            "idempotency_key": _key("mcp-sale"),
        }

        first = tools.create_no_invoice_sale(arguments)
        assert first["ok"] is True
        data = first["result"]["data"]
        assert data["source_type"] == "no_invoice"
        assert data["customer_id"] is None
        assert data["idempotent_replay"] is False

        replay = tools.create_no_invoice_sale(arguments)
        assert replay["result"]["data"]["sale_id"] == data["sale_id"]
        assert replay["result"]["data"]["idempotent_replay"] is True
        assert db.query(models.SaleOrder).count() == orders_before + 1


class Test收件原件上传:
    def test_只生成草稿且同文件不重复登记(self, mcp, tmp_path):
        tools, db = mcp
        original = tmp_path / "mcp-original.pdf"
        original.write_bytes(b"%PDF-1.4 fictional original for mcp upload")
        invoices_before = db.query(models.Invoice).count()
        intakes_before = db.query(models.InvoiceIntake).count()

        created = tools.upload_invoice_intake({"file_path": str(original)})
        assert created["status"] == "pending"
        assert created["duplicate"] is False
        assert created["original_filename"] == "mcp-original.pdf"
        assert created["invoice_id"] is None

        again = tools.upload_invoice_intake({"file_path": str(original)})
        assert again["id"] == created["id"]
        assert again["duplicate"] is True

        assert db.query(models.InvoiceIntake).count() == intakes_before + 1
        # 上传只生成草稿，不记账
        assert db.query(models.Invoice).count() == invoices_before

    def test_不支持的原件后缀被拒(self, mcp, tmp_path):
        tools, db = mcp
        note = tmp_path / "note.txt"
        note.write_text("不是发票原件", encoding="utf-8")
        intakes_before = db.query(models.InvoiceIntake).count()

        with pytest.raises(BusinessError) as caught:
            tools.upload_invoice_intake({"file_path": str(note)})
        assert caught.value.code is ErrorCode.INTAKE_UNSUPPORTED_FORMAT
        assert db.query(models.InvoiceIntake).count() == intakes_before

    def test_缺本机路径明确拒绝(self, mcp):
        tools, _ = mcp
        with pytest.raises(BusinessError) as caught:
            tools.upload_invoice_intake({})
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
