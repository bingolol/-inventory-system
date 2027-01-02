"""错误引导和 OperationResult 一致性测试

验证：
1. 所有写操作返回 OperationResult 格式
2. 所有错误返回 ai_instruction
3. 更新/删除操作返回 OperationResult
"""

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Invoice, PurchaseOrder
from tests.integration.test_red_invoice_lines import _business_rows


# Use integration/conftest's actual guarded HTTP Session and separately
# provided historical fixture Session. The former local plain-engine override
# could not prove physical DML or actual audit effects.
def _invoice_payload(client, invoice_no, **overrides):
    """真实普通进项蓝票：明确实际商品、供应商、业务日期和采购用途。"""
    body = {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": "0.13",
        "amount_without_tax": 10000,
        "tax_amount": 1300,
        "amount_with_tax": 11300,
        "counterparty_name": "供应商A",
        "issue_date": "2026-06-19",
        "purchase_order_action": "auto_create",
        "purpose": "resale",
        "payment_method": "company",
    }
    body.update(overrides)
    h = make_headers(account_id=get_account_id())
    product, _ = api_create_product(client, h)
    supplier, _ = api_create_supplier(client, h, name=body["counterparty_name"])
    body["partner_id"] = supplier
    # These synthetic source purchases actually occur on the invoicing day.
    body["business_date"] = body["issue_date"]
    body["items"] = [{
        "product_id": product, "quantity": 1, "unit_price": str(body["amount_without_tax"]),
        "tax_rate": body["tax_rate"], "tax_amount": str(body["tax_amount"]),
        "amount_with_tax": str(body["amount_with_tax"]),
    }]
    return body


# ═══════════════════════════════════════════════════════════
# 测试 1: 发票创建失败时返回 ai_instruction
# ═══════════════════════════════════════════════════════════

def test_invoice_duplicate_returns_ai_instruction(client, db):
    """发票号码重复时，返回结构化错误包含 ai_instruction"""
    first = _invoice_payload(client, "INV-DUP-001")
    second = _invoice_payload(client, "INV-DUP-001",
        amount_without_tax=5000, tax_amount=650, amount_with_tax=5650,
        counterparty_name="供应商B", issue_date="2026-06-20")
    created = client.post("/api/invoices", json=first, headers={"X-Account-ID": "1"})
    assert created.status_code == 200, created.text
    before = _business_rows(db)
    response = client.post("/api/invoices", json=second, headers={"X-Account-ID": "1"})
    assert _business_rows(db) == before, response.text

    assert response.status_code == 409
    data = response.json()
    assert "error" in data
    assert data["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"
    assert "ai_instruction" in data["error"]
    assert "STOP_RETRYING" in data["error"]["ai_instruction"]


# ═══════════════════════════════════════════════════════════
# 测试 2: 发票创建成功返回 OperationResult
# ═══════════════════════════════════════════════════════════

def test_invoice_create_returns_operation_result(client, db):
    """发票创建成功时，返回 OperationResult 格式"""
    response = client.post("/api/invoices", json=_invoice_payload(client, "INV-OR-001"),
                          headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["operation"] == "create"
    assert data["entity_type"] == "invoice"
    assert "ai_hint" in data
    invoice = db.get(Invoice, data["entity_id"])
    assert invoice.account_id == get_account_id() and invoice.amount_with_tax_l1 == 11300
    order = db.get(PurchaseOrder, invoice.related_order_id)
    assert order.source_invoice_id == invoice.id and order.total_price_l1 == 11300


# ═══════════════════════════════════════════════════════════
# 测试 3: 发票更新返回 OperationResult
# ═══════════════════════════════════════════════════════════

def test_invoice_update_returns_operation_result(client, db):
    """已挂单发票拒绝更新，可编辑的未挂单蓝票返回统一操作结果。"""
    from tests.integration.test_invoice_update import _create_manual_invoice, _posted_purchase_invoice
    posted_id, _, _ = _posted_purchase_invoice(client)
    before = _business_rows(db)
    refused = client.put(f"/api/invoices/{posted_id}", json={"notes": "更新备注"},
                         headers={"X-Account-ID": "1"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    assert _business_rows(db) == before
    invoice_id = _create_manual_invoice(client, db=db)
    assert invoice_id != posted_id

    response = client.put(f"/api/invoices/{invoice_id}", json={
        "notes": "更新备注"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["success"] is True
    assert data["operation"] == "update"
    assert data["entity_type"] == "invoice"
    db.expire_all()
    assert db.get(Invoice, invoice_id).notes == "更新备注"


# ═══════════════════════════════════════════════════════════
# 测试 4: 发票删除被只读中间件阻止，返回错误引导
# ═══════════════════════════════════════════════════════════

def test_invoice_delete_blocked_by_readonly_middleware(client, db):
    """发票DELETE被只读中间件拦截，返回403和ai_instruction引导使用红冲"""
    # 先创建
    create_resp = client.post("/api/invoices", json=_invoice_payload(client, "INV-DEL-001"),
                              headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200, create_resp.text
    invoice_id = create_resp.json()["data"]["id"]
    before = _business_rows(db)

    # 删除（被只读中间件拦截）
    response = client.delete(f"/api/invoices/{invoice_id}", headers={"X-Account-ID": "1"})

    assert response.status_code == 403
    data = response.json()
    assert data["error"]["code"] == "READONLY_DATA"
    assert "reverse" in data["error"]["message"]
    assert "ai_instruction" in data["error"]
    assert "STOP_RETRYING" in data["error"]["ai_instruction"]
    assert _business_rows(db) == before
