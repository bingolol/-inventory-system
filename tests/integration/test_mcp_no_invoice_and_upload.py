"""MCP 侧补齐三条此前只有 HTTP 能做的能力：收件原件上传、无票采购、无票销售。

判据落在「与 HTTP 同一个业务入口」上：三个工具只做入参转换与结果整形，业务写入
分别走 CreateInvoiceIntake + ExtractInvoiceIntake、CreateNoInvoicePurchase、
CreateNoInvoiceSale，不另写一套业务逻辑；会话、事务与写权限由 tool_dispatcher 提供。
"""
import asyncio
import json
import uuid
from pathlib import Path

import pytest

import database
import models
from errors import BusinessError, ErrorCode
from helpers import assert_tools_registered, get_account_id
from test_support.auth import ensure_test_user, issue_test_token


@pytest.fixture
def mcp(client, db, monkeypatch):
    """用真实普通成员凭据及发现到的永久代际，显式选择独立合成账套。"""
    from mcp_server import account_context, tools

    account_id = get_account_id()
    user = ensure_test_user(db, account_id=account_id, username="mcp-no-invoice-member", role="user")
    assert user.account_id == account_id and user.role == "user"
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", issue_test_token(db, user))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    book, = context["accounts"]
    assert book["id"] == account_id and len(book["ledger_uid"]) == 32
    selected = tools.set_current_account({
        "account_id": account_id, "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })
    assert selected["ok"] and selected["current_account"] == book
    return tools, db


def _all_table_snapshot(db):
    db.expire_all()
    return tuple(
        (table.name, tuple(tuple(row) for row in db.execute(
            table.select().order_by(*table.primary_key.columns))))
        for table in database.Base.metadata.sorted_tables
    )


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
            "business_date": "2026-06-02", "payment_status": "unpaid",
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


def _service_sale_args(tools):
    product_id = _product_id(tools, _key("MCP-REPLAY-SVC"), track_inventory=False,
                             name="模拟无票维修服务")
    return {
        "business_date": "2026-06-02", "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": 1, "gross_unit_price": "240.00"}],
        "evidence": "模拟：维修服务", "notes": "模拟单",
        "idempotency_key": _key("mcp-replay"),
    }


def _posted_counts(db):
    from models_finance import AccountMove

    db.expire_all()
    return tuple(db.query(model).count() for model in (
        models.SaleOrder, models.Invoice, models.Receipt, models.BankTransaction, models.StockMove, AccountMove,
    ))


def test_no_invoice_sale_preview_validates_product_and_rolls_back(mcp):
    tools, db = mcp
    args = _service_sale_args(tools)
    before = _posted_counts(db)
    notes_before = (db.query(models.OperationLog).count(), db.query(models.AuditLog).count())
    all_before = _all_table_snapshot(db)

    bad = {**args, "items": [{"product_id": 999999, "quantity": 1, "gross_unit_price": "240.00"}]}
    with pytest.raises(BusinessError) as excinfo:
        tools.create_no_invoice_sale({**bad, "dry_run": True})
    assert excinfo.value.code is ErrorCode.PRODUCT_NOT_FOUND
    assert _posted_counts(db) == before
    assert (db.query(models.OperationLog).count(), db.query(models.AuditLog).count()) == notes_before
    assert _all_table_snapshot(db) == all_before

    preview = tools.create_no_invoice_sale({**args, "dry_run": True})
    assert preview["dry_run"] is True
    assert preview["preview_scope"] == "posting"
    assert preview["amount_with_tax"] == 240
    assert "sale_id" not in preview
    assert _posted_counts(db) == before
    assert (db.query(models.OperationLog).count(), db.query(models.AuditLog).count()) == notes_before
    assert _all_table_snapshot(db) == all_before


@pytest.mark.parametrize("status", ["paid", "partial"])
def test_mcp_preview_and_submit_cannot_claim_no_invoice_receipt(mcp, status):
    tools, db = mcp
    args = {**_service_sale_args(tools), "payment_status": status}
    before = _posted_counts(db)
    for dry_run in (True, False, False):
        with pytest.raises(BusinessError) as exc:
            tools.create_no_invoice_sale({**args, "dry_run": dry_run})
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert exc.value.data["field"] == "payment_status"
        assert "create_receipt" in exc.value.ai_instruction
        assert _posted_counts(db) == before


def test_no_invoice_company_receipt_requires_explicit_bank_and_replays_once(mcp):
    tools, db = mcp
    sale_id = tools.create_no_invoice_sale(_service_sale_args(tools))["result"]["entity_id"]
    first_bank = tools.add_bank_account({"bank_name": "模拟非目标账户",
                                         "account_number": _key("not-used")})["bank_account"]["id"]
    bank_id = tools.add_bank_account({"bank_name": "模拟明确选择账户",
                                      "account_number": _key("correct-bank")})["bank_account"]["id"]
    before = _posted_counts(db)
    args = {
        "sale_order_id": sale_id, "amount": 240, "receipt_date": "2026-06-02",
        "receipt_method": "company", "idempotency_key": _key("explicit-sale-receipt"),
    }
    for dry_run in (True, False):
        with pytest.raises(BusinessError) as exc:
            tools.create_receipt({**args, "dry_run": dry_run})
        assert exc.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == "bank_account_id"
        assert _posted_counts(db) == before
    explicit = {**args, "bank_account_id": bank_id}
    assert tools.create_receipt({**explicit, "dry_run": True})["bank_account_id"] == bank_id
    assert _posted_counts(db) == before
    posted = tools.create_receipt(explicit)["result"]["entity_id"]
    replay = tools.create_receipt(explicit)["result"]["entity_id"]
    assert replay == posted
    current = _posted_counts(db)
    assert current[:3] == (before[0], before[1], before[2] + 1)
    assert current[3] == before[3] + 1
    receipt = db.get(models.Receipt, posted)
    assert receipt.settled_entity_id == sale_id and receipt.bank_account_id == bank_id
    assert db.get(models.BankAccount, first_bank).balance_l4 == 0
    assert tools.get_sale_order({"order_id": sale_id})["order"]["payment_status"] == "paid"


@pytest.mark.parametrize("foreign_bank", [False, True])
def test_receipt_preview_and_submit_reject_invalid_bank_in_same_way(mcp, foreign_bank, client):
    tools, db = mcp
    sale_id = tools.create_no_invoice_sale(_service_sale_args(tools))["result"]["entity_id"]
    bank_id = 999999
    if foreign_bank:
        account = client.post("/api/accounts", json={
            "name": "模拟备选账本", "code": _key("bank-book"), "type": "company",
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        })
        assert account.status_code == 200, account.text
        book = account.json()
        bank = client.post("/api/bank-accounts", headers={
            "X-Account-ID": str(book["id"]), "X-Ledger-UID": book["ledger_uid"],
        }, json={"bank_name": "模拟异账银行", "account_number": "TEST-FOREIGN", "balance": "0"})
        assert bank.status_code == 200, bank.text
        bank_id = bank.json()["id"]
        assert bank.json()["account_id"] == book["id"] != get_account_id()
    else:
        assert db.get(models.BankAccount, bank_id) is None  # distinct missing-ID control
    args = {
        "sale_order_id": sale_id, "amount": 240, "receipt_date": "2026-06-02",
        "receipt_method": "company", "bank_account_id": bank_id,
        "idempotency_key": _key("mcp-invalid-bank"),
    }
    before = _posted_counts(db)
    all_before = _all_table_snapshot(db)
    for dry_run in (True, False):
        with pytest.raises(BusinessError) as excinfo:
            tools.create_receipt({**args, "dry_run": dry_run})
        assert excinfo.value.code is ErrorCode.BANK_ACCOUNT_NOT_FOUND
        assert _posted_counts(db) == before
        assert _all_table_snapshot(db) == all_before


def test_no_invoice_sale_replay_matches_original_facts_even_after_receipt(mcp):
    tools, db = mcp
    args = _service_sale_args(tools)
    first = tools.create_no_invoice_sale(args)["result"]
    sale_id = first["entity_id"]
    record = db.query(models.OperationLog).filter_by(
        entity_type="sale_order", entity_id=sale_id, operation="record_request",
    ).one()
    assert set(record.business_source) == {"model", "kind", "fingerprint", "original_receipt"}
    assert record.business_source["original_receipt"]["order_id"] == sale_id
    assert record.business_source["original_receipt"]["total_price"] == "240.00"
    assert record.business_source["model"] == "sale_order"
    assert len(record.business_source["fingerprint"]) == 64
    assert all(ch in "0123456789abcdef" for ch in record.business_source["fingerprint"])
    assert args["evidence"] not in record.detail and args["notes"] not in record.detail
    bank_id = tools.add_bank_account({"bank_name": "模拟微信入账",
                                      "account_number": "SIM-REPLAY-001"})["bank_account"]["id"]
    tools.create_receipt({
        "sale_order_id": sale_id, "amount": 240, "receipt_date": "2026-06-02",
        "receipt_method": "company", "bank_account_id": bank_id,
    })
    before = _posted_counts(db)

    equivalent = {**args, "items": [{**args["items"][0], "gross_unit_price": "240.000000"}]}
    replay = tools.create_no_invoice_sale(equivalent)["result"]["data"]
    assert replay["idempotent_replay"] is True
    assert replay["sale_id"] == sale_id
    assert replay["payment_status"] == "paid"
    assert _posted_counts(db) == before

    changed = {**args, "items": [{**args["items"][0], "gross_unit_price": "241.00"}]}
    for dry_run in (True, False):
        with pytest.raises(BusinessError) as excinfo:
            tools.create_no_invoice_sale({**changed, "dry_run": dry_run})
        assert excinfo.value.code is ErrorCode.DUPLICATE_ENTRY
        assert _posted_counts(db) == before
    assert tools.get_sale_order({"order_id": sale_id})["order"]["total_price"] == 240


def test_no_invoice_sale_legacy_key_without_request_record_fails_safe(mcp):
    from datetime import datetime

    from enums import OrderSourceKind

    tools, db = mcp
    args = _service_sale_args(tools)
    legacy = models.SaleOrder(
        account_id=get_account_id(), order_no=_key("mcp-old"), order_type="retail",
        total_price_l1=240, tax_amount_l1=2.38, has_invoice_l1=False,
        payment_status="unpaid", status="completed",
        source_type=OrderSourceKind.NO_INVOICE, idempotency_key=args["idempotency_key"],
        sale_date_l1=datetime(2026, 6, 2),
    )
    db.add(legacy)
    db.commit()
    before = _posted_counts(db)

    for dry_run in (True, False):
        with pytest.raises(BusinessError) as excinfo:
            tools.create_no_invoice_sale({**args, "dry_run": dry_run})
        assert excinfo.value.code is ErrorCode.DUPLICATE_ENTRY
        assert f"#{legacy.id}" in str(excinfo.value)
        assert _posted_counts(db) == before


def test_cancel_sale_tool_describes_frontend_approval(mcp):
    tools, _ = mcp
    spec = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "cancel_sale_order")
    assert "没有确认闸" not in spec["description"]
    assert "待确认令牌" in spec["description"]
    assert "界面批准" in spec["description"]


def test_no_invoice_sale_preview_rolls_back_inventory_and_finance(mcp):
    tools, db = mcp
    supplier = _supplier_id(tools, "模拟预演入库供应商")
    product = _product_id(tools, _key("MCP-PREVIEW-STOCK"))
    tools.create_no_invoice_purchase({
        "supplier_id": supplier, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product, "quantity": 10, "unit_price": "100.00"}],
        "idempotency_key": _key("mcp-preview-stock"),
    })
    before = _posted_counts(db)
    costs_before = db.query(models.Inventory).filter_by(product_id=product).one().quantity_l4
    preview = tools.create_no_invoice_sale({
        "business_date": "2026-06-02", "payment_status": "unpaid",
        "items": [{"product_id": product, "quantity": 4, "gross_unit_price": "113.00"}],
        "idempotency_key": _key("mcp-trial-stock"), "dry_run": True,
    })
    assert preview["amount_with_tax"] == 452
    assert _posted_counts(db) == before
    assert db.query(models.Inventory).filter_by(product_id=product).one().quantity_l4 == costs_before

def test_receipt_method_guidance_for_verified_company_wechat(mcp):
    from enums import PAYMENT_METHOD_VALUES
    from mcp_server import server

    tools, db = mcp
    tool = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "create_receipt")
    method = tool["inputSchema"]["properties"]["receipt_method"]
    assert method["enum"] == list(PAYMENT_METHOD_VALUES)
    sale_id = tools.create_no_invoice_sale(_service_sale_args(tools))["result"]["entity_id"]
    bank_id = tools.add_bank_account({"bank_name": "模拟经营微信A",
                                      "account_number": _key("wechat-guidance")})["bank_account"]["id"]
    base = {"sale_order_id": sale_id, "amount": 1, "bank_account_id": bank_id,
            "receipt_date": "2026-06-02", "dry_run": True}
    before = _posted_counts(db)

    def call(method_value):
        result = asyncio.run(server.call_tool("create_receipt", {**base, "receipt_method": method_value}))
        blocks = result if isinstance(result, list) else result.content
        return json.loads(blocks[0].text)

    rejected = call("微信")
    assert rejected["ok"] is False and rejected["error"]["code"] == "VALIDATION_ERROR"
    assert "微信是渠道" in rejected["error"]["ai_instruction"]
    assert "bank_account_id" in rejected["error"]["ai_instruction"]
    assert "事实已核实就不重复追问" in rejected["error"]["ai_instruction"]
    assert "微信是渠道" in method["description"]
    assert "微信是渠道" in tool["description"]

    preview = call("company")
    assert preview["ok"] and preview["dry_run"] and preview["bank_account_id"] == bank_id
    assert preview["receipt_method"] == "company" and _posted_counts(db) == before


def test_unauthenticated_or_unselected_mcp_cannot_upload_or_post(mcp, monkeypatch, tmp_path):
    from mcp_server import account_context, server
    from workspace import get_pdfs_dir, get_test_run_id

    tools, db = mcp
    sale = _service_sale_args(tools)
    supplier_id = _supplier_id(tools, "模拟未授权采购供应商")
    product_id = _product_id(tools, _key("MCP-UNAUTHORIZED-STOCK"))
    purchase = {
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "10.00"}],
        "idempotency_key": _key("mcp-unauthorized-purchase"),
    }
    original = tmp_path / "isolated-authorization.pdf"
    original.write_bytes(b"%PDF-1.4 fictional isolated authentication test")
    assert get_test_run_id()
    selected = tools.get_connection_context({})["current_account"]
    pdf_dir = Path(get_pdfs_dir()) / selected["ledger_uid"]
    files_before = tuple(sorted(p.name for p in pdf_dir.glob("*")))
    before = _all_table_snapshot(db)
    requests = (
        ("upload_invoice_intake", {"file_path": str(original)}),
        ("create_no_invoice_sale", sale),
        ("create_no_invoice_sale", {**sale, "dry_run": True}),
        ("create_no_invoice_purchase", purchase),
        ("create_no_invoice_purchase", {**purchase, "dry_run": True}),
    )

    def reject_all(code):
        for name, arguments in requests:
            result = asyncio.run(server.call_tool(name, dict(arguments)))
            assert result.isError
            payload = json.loads(result.content[0].text)
            assert payload["ok"] is False and payload["error"]["code"] == code
            assert "confirm_token" not in payload
            assert _all_table_snapshot(db) == before
            assert tuple(sorted(p.name for p in pdf_dir.glob("*"))) == files_before

    with monkeypatch.context() as anonymous:
        anonymous.delenv("INVENTORY_MCP_ACCESS_TOKEN")
        reject_all("AUTH_REQUIRED")
    with monkeypatch.context() as unselected:
        unselected.setattr(account_context, "_current_account_id", 0)
        unselected.setattr(account_context, "_current_ledger_uid", None)
        unselected.setattr(account_context, "_current_lifecycle_revision", None)
        reject_all("ACCOUNT_SELECTION_REQUIRED")

    # 同一真实会话恢复后的合法预演确实到达业务入口，而不因拒绝损坏选择。
    assert tools.get_connection_context({})["current_account"] == selected
    preview = tools.create_no_invoice_sale({**sale, "dry_run": True})
    assert preview["dry_run"] is True and preview["amount_with_tax"] == 240
    assert _all_table_snapshot(db) == before
    assert tuple(sorted(p.name for p in pdf_dir.glob("*"))) == files_before
