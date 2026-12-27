"""错误引导和 OperationResult 一致性测试

验证：
1. 所有写操作返回 OperationResult 格式
2. 所有错误返回 ai_instruction
3. 更新/删除操作返回 OperationResult
"""

import pytest

from test_support.http_client import IsolatedTestClient as TestClient
from helpers import add_order_action

from main import app
from database import get_db, Base
import database


# 测试数据库：临时文件库与其会话工厂由 db_builder 一并返回，不再在导入期另建一个
# sessionmaker（两处各绑一次引擎，改动时容易只改一处）。
from test_support.db_builder import make_temp_file_db
test_engine, TestingSessionLocal, _db_cleanup = make_temp_file_db("errguide_")


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """每个测试前重建数据库"""
    monkeypatch.setattr(database, '_engine', test_engine)
    monkeypatch.setattr(database, 'SessionLocal', TestingSessionLocal)
    Base.metadata.create_all(bind=test_engine)

    from factories import ensure_default_account
    _db = TestingSessionLocal()
    try:
        ensure_default_account(_db)
    finally:
        _db.close()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield
    Base.metadata.drop_all(bind=test_engine)
    app.dependency_overrides.clear()


def _invoice_payload(invoice_no, **overrides):
    """普通建票 payload：蓝票必须带建单动作与明细行。"""
    body = {
        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_without_tax": 10000,
        "tax_amount": 1300,
        "amount_with_tax": 11300,
        "counterparty_name": "供应商A",
        "issue_date": "2026-06-19",
    }
    body.update(overrides)
    return add_order_action(body)


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


# ═══════════════════════════════════════════════════════════
# 测试 1: 发票创建失败时返回 ai_instruction
# ═══════════════════════════════════════════════════════════

def test_invoice_duplicate_returns_ai_instruction(client):
    """发票号码重复时，返回结构化错误包含 ai_instruction"""
    # 第一次创建
    client.post("/api/invoices", json=_invoice_payload("INV-DUP-001"),
                headers={"X-Account-ID": "1"})

    # 第二次创建（重复发票号）
    response = client.post("/api/invoices", json=_invoice_payload(
        "INV-DUP-001",  # 重复
        amount_without_tax=5000, tax_amount=650, amount_with_tax=5650,
        counterparty_name="供应商B", issue_date="2026-06-20",
    ), headers={"X-Account-ID": "1"})

    assert response.status_code == 409
    data = response.json()
    assert "error" in data
    assert data["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"
    assert "ai_instruction" in data["error"]
    assert "STOP_RETRYING" in data["error"]["ai_instruction"]


# ═══════════════════════════════════════════════════════════
# 测试 2: 发票创建成功返回 OperationResult
# ═══════════════════════════════════════════════════════════

def test_invoice_create_returns_operation_result(client):
    """发票创建成功时，返回 OperationResult 格式"""
    response = client.post("/api/invoices", json=_invoice_payload("INV-OR-001"),
                          headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["operation"] == "create"
    assert data["entity_type"] == "invoice"
    assert "ai_hint" in data


# ═══════════════════════════════════════════════════════════
# 测试 3: 发票更新返回 OperationResult
# ═══════════════════════════════════════════════════════════

def test_invoice_update_returns_operation_result(client):
    """已挂单发票拒绝更新，可编辑的未挂单蓝票返回统一操作结果。"""
    from tests.integration.test_invoice_update import _create_manual_invoice
    created = client.post("/api/invoices", json=_invoice_payload("INV-UPD-001"),
                          headers={"X-Account-ID": "1"})
    assert created.status_code == 200, created.text
    posted_id = created.json()["data"]["id"]
    refused = client.put(f"/api/invoices/{posted_id}", json={"notes": "更新备注"},
                         headers={"X-Account-ID": "1"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    invoice_id = _create_manual_invoice(client)
    assert invoice_id != posted_id

    response = client.put(f"/api/invoices/{invoice_id}", json={
        "notes": "更新备注"
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["success"] is True
    assert data["operation"] == "update"
    assert data["entity_type"] == "invoice"


# ═══════════════════════════════════════════════════════════
# 测试 4: 发票删除被只读中间件阻止，返回错误引导
# ═══════════════════════════════════════════════════════════

def test_invoice_delete_blocked_by_readonly_middleware(client):
    """发票DELETE被只读中间件拦截，返回403和ai_instruction引导使用红冲"""
    # 先创建
    create_resp = client.post("/api/invoices", json=_invoice_payload("INV-DEL-001"),
                              headers={"X-Account-ID": "1"})
    invoice_id = create_resp.json()["data"]["id"]

    # 删除（被只读中间件拦截）
    response = client.delete(f"/api/invoices/{invoice_id}", headers={"X-Account-ID": "1"})

    assert response.status_code == 403
    data = response.json()
    assert data["error"]["code"] == "READONLY_DATA"
    assert "reverse" in data["error"]["message"]
    assert "ai_instruction" in data["error"]
    assert "STOP_RETRYING" in data["error"]["ai_instruction"]
