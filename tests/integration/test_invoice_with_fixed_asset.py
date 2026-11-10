"""固定资产发票复合接口测试 - TDD 循环

Behavior 1: 发票含税金额 = 资产原值（强一致）
Behavior 2: 发票金额三件套自动计算且平衡
Behavior 3: 事务回滚：资产创建失败 → 发票也撤销
Behavior 4: 发票号码重复 → 整体拒绝
Behavior 5: 返回值包含发票和资产完整信息
Behavior 6: 更新发票金额 → 资产原值自动同步
Behavior 7: 删除发票 → 关联资产自动删除
Behavior 8: 更新资产原值 → 发票金额自动同步
Behavior 9: 删除资产 → 关联发票清空
Behavior 10: 发票金额计算使用 AccountingEngine
"""

import sys
import os
import pytest
from decimal import Decimal

from test_support.http_client import IsolatedTestClient as TestClient

from main import app
from database import get_db, Base
import database
import models
from helpers import get_entity_id


def _extract_data(resp_json):
    """从 AI Gateway 响应中提取 data 字段"""
    if isinstance(resp_json, dict) and "entity" in resp_json and isinstance(resp_json.get("entity"), dict):
        ent = resp_json["entity"]
        if "data" in ent:
            return ent["data"]
    if isinstance(resp_json, dict) and "data" in resp_json:
        return resp_json["data"]
    return resp_json

from accounting_engine import AccountingEngine


# 测试数据库（文件 SQLite，唯一路径）：临时库与会话工厂由 db_builder 一并返回，
# 不再在导入期另建一个 sessionmaker。
from test_support.db_builder import make_temp_file_db
test_engine, TestingSessionLocal, _db_cleanup = make_temp_file_db("invasset_")


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """每个测试前重建数据库，并完全隔离生产数据库"""
    # 覆盖 database 模块的全局变量，确保完全隔离
    # _engine 是私有全局，get_engine() 读取它；SessionLocal 是 session 工厂
    monkeypatch.setattr(database, '_engine', test_engine)
    monkeypatch.setattr(database, 'SessionLocal', TestingSessionLocal)

    # 创建表
    Base.metadata.create_all(bind=test_engine)

    from factories import ensure_default_account
    _db = TestingSessionLocal()
    try:
        ensure_default_account(_db)
    finally:
        _db.close()

    # 覆盖 FastAPI 依赖
    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    yield

    # 清理
    Base.metadata.drop_all(bind=test_engine)
    app.dependency_overrides.clear()


# ── 隔离验证测试 ──

@pytest.fixture(scope="module")
def prod_db_url():
    """隔离验证的基线：module 级 fixture 先于 function 级 setup_db 装配，此时读到的
    仍是生产 engine；写进模块常量会在导入期取值、被 setup_db 的 monkeypatch 甩开。"""
    return str(database.get_engine().url)


@pytest.mark.golden
def test_database_isolation(prod_db_url):
    """验证测试数据库与生产数据库完全隔离"""
    # 测试 engine 应该指向临时数据库
    test_url = str(test_engine.url)
    assert "invasset_" in test_url, f"测试 engine 未指向测试数据库: {test_url}"

    # 生产 engine URL 应该指向原始数据库
    assert "invasset_" not in prod_db_url, f"生产 engine 被污染: {prod_db_url}"

    # 两者应该不同
    assert test_url != prod_db_url, "测试数据库与生产数据库路径相同"


@pytest.fixture(autouse=True)
def disable_readonly_middleware(monkeypatch):
    from middleware.readonly_middleware import ReadonlyMiddleware
    original_call = ReadonlyMiddleware.__call__
    async def fake_call(self, scope, receive, send):
        if scope.get("type") != "http":
            return await original_call(self, scope, receive, send)
        return await self.app(scope, receive, send)
    monkeypatch.setattr(ReadonlyMiddleware, '__call__', fake_call)


@pytest.fixture
def client():
    """测试客户端"""
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


# ── 辅助函数 ──

def _create_product(client):
    resp = client.post("/api/products", json={
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": "测试商品", "sku": "TEST-SKU", "category": "测试",
        "unit": "个", "purchase_price": 100, "sale_price": 200,
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200
    return get_entity_id(resp.json())


# ── Behavior 1: 发票含税金额 = 资产原值（Critical）──

@pytest.mark.golden
def test_invoice_amount_equals_asset_original_value(client):
    """发票含税金额必须等于固定资产原值，由代码强保证"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-001",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商A",
        "seller_name": "供应商A",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-001",
            "asset_name": "测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = _extract_data(response.json())

    invoice_amount = Decimal(data["amount_with_tax"])
    asset_value = Decimal(data["fixed_asset"]["original_value"])

    assert invoice_amount == asset_value == Decimal("11300.00"), \
        f"发票金额 {invoice_amount} != 资产原值 {asset_value}"


def test_fixed_asset_invoice_skips_line_total_validation(client):
    """固定资产票的占位明细不参与行合计，原值以整票金额为准（ADR-0004 例外）"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-LINE-001",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商A",
        "seller_name": "供应商A",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{
            "product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13,
            "tax_amount": 13, "amount_with_tax": 113,
        }],
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-LINE-001",
            "asset_name": "测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19",
        },
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200, response.text
    data = _extract_data(response.json())
    assert data["related_order_type"] == "fixed_asset"
    assert Decimal(data["fixed_asset"]["original_value"]) == Decimal("11300.00")


# ── Behavior 2: 发票金额三件套自动计算且平衡（Critical）──

@pytest.mark.golden
def test_invoice_amounts_auto_calculated_and_balanced(client):
    """只传含税金额和税率，系统自动计算不含税金额和税额，且三者平衡"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-002",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 22600,
        "tax_amount": 2600,
        "counterparty_name": "供应商B",
        "seller_name": "供应商B",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-002",
            "asset_name": "测试设备B",
            "salvage_rate": 0.05,
            "useful_life": 120,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    inv = _extract_data(response.json())

    amount_without_tax = Decimal(inv["amount_without_tax"])
    tax_amount = Decimal(inv["tax_amount"])
    amount_with_tax = Decimal(inv["amount_with_tax"])

    assert amount_without_tax == Decimal("20000.00"), f"不含税金额错误: {amount_without_tax}"
    assert tax_amount == Decimal("2600.00"), f"税额错误: {tax_amount}"

    assert amount_without_tax + tax_amount == amount_with_tax, \
        f"金额不平衡: {amount_without_tax} + {tax_amount} != {amount_with_tax}"


# ── Behavior 3: 事务回滚 — 资产创建失败 → 发票也撤销（High）──

@pytest.mark.golden
def test_rollback_on_duplicate_invoice(client):
    """发票号码重复时，整个事务回滚，发票和资产都不创建"""
    pid = _create_product(client)
    body1 = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-ROLLBACK",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商C",
        "seller_name": "供应商C",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-ROLLBACK",
            "asset_name": "设备C",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    response1 = client.post("/api/invoices/quick", json=body1, headers={"X-Account-ID": "1"})
    assert response1.status_code == 200, response1.text

    body2 = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-ROLLBACK",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 5650,
        "tax_amount": 650,
        "counterparty_name": "供应商D",
        "seller_name": "供应商D",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-ROLLBACK-2",
            "asset_name": "设备D",
            "salvage_rate": 0.05,
            "useful_life": 36,
            "start_date": "2026-06-19"
        }
    }
    response2 = client.post("/api/invoices/quick", json=body2, headers={"X-Account-ID": "1"})
    assert response2.status_code == 409, response2.text

    invoice_list = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_list.status_code == 200
    invoices = invoice_list.json()["items"]
    assert any(inv["invoice_no"] == "FA-INV-ROLLBACK" for inv in invoices)

    asset_list = client.get("/api/fixed-assets", headers={"X-Account-ID": "1"})
    assert asset_list.status_code == 200
    assets = asset_list.json()["items"]
    assert not any(a["asset_code"] == "FA-ROLLBACK-2" for a in assets)


# ── Behavior 4: 发票号码重复 → 整体拒绝（Medium）──

@pytest.mark.golden
def test_duplicate_invoice_number_returns_structured_error(client):
    """发票号码重复时返回结构化错误，包含错误码和AI指令"""
    pid = _create_product(client)
    client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DUP",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商E",
        "seller_name": "供应商E",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DUP",
            "asset_name": "设备E",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DUP",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 5650,
        "tax_amount": 650,
        "counterparty_name": "供应商F",
        "seller_name": "供应商F",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DUP-2",
            "asset_name": "设备F",
            "salvage_rate": 0.05,
            "useful_life": 36,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "INVOICE_DUPLICATE_NUMBER"
    assert "FA-INV-DUP" in error["message"]
    assert "STOP_RETRYING" in error["ai_instruction"]


# ── Behavior 5: 返回值包含发票和资产完整信息（Medium）──

@pytest.mark.golden
def test_response_contains_complete_invoice_and_asset_info(client):
    """返回值包含发票和资产的完整信息，包括关联ID"""
    pid = _create_product(client)
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-COMPLETE",
        "direction": "in",
        "invoice_type": "special",
        "tax_rate": 0.09,
        "amount_with_tax": 10900,
        "tax_amount": 900,
        "counterparty_name": "供应商G",
        "seller_name": "供应商G",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "notes": "测试完整信息",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.09}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-COMPLETE",
            "asset_name": "完整设备",
            "category": "机器设备",
            "salvage_rate": 0.10,
            "useful_life": 120,
            "depreciation_method": "双倍余额递减法",
            "start_date": "2026-07-01",
            "asset_status": "在用"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    data = _extract_data(response.json())

    inv = data
    assert inv["invoice_no"] == "FA-INV-COMPLETE"
    assert inv["direction"] == "in"
    assert inv["invoice_type"] == "special"
    assert inv["tax_rate"] == 0.09
    assert inv["amount_without_tax"] == 10000.0
    assert inv["tax_amount"] == 900.0
    assert inv["amount_with_tax"] == 10900.0
    assert inv["counterparty_name"] == "供应商G"
    assert inv["notes"] == "测试完整信息"
    assert inv["related_order_type"] == "fixed_asset"
    assert inv["related_order_id"] is not None

    asset = data["fixed_asset"]
    assert asset["asset_code"] == "FA-COMPLETE"
    assert asset["name"] == "完整设备"
    assert asset["original_value"] == "10900.00"
    assert asset["start_date"] == "2026-07-01"

    assert inv["related_order_id"] == asset["id"]


# ═══════════════════════════════════════════════════════════
# Behavior 6-9: 更新/删除联动
# ═══════════════════════════════════════════════════════════

# ── Behavior 6: 更新发票金额 → 资产原值自动同步（High）──

@pytest.mark.golden
def test_update_invoice_amount_syncs_asset(client):
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-UPD",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商H",
        "seller_name": "供应商H",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-UPD",
            "asset_name": "待更新设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200
    cr_data = _extract_data(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    update_resp = client.put(f"/api/fixed-assets/{asset_id}/with-invoice", json={
        "original_value": 22600, "tax_amount": 2600
    }, headers={"X-Account-ID": "1"})
    assert update_resp.status_code == 200

    inv = update_resp.json()["invoice"]
    assert inv["amount_with_tax"] == 22600.0
    assert inv["amount_without_tax"] == 20000.0
    assert inv["tax_amount"] == 2600.0

    asset = update_resp.json()["asset"]
    assert asset["original_value"] == 22600.0


# ── Behavior 7: 冲红发票 → 原发票标记为已冲红，资产保留（High）──

def test_reverse_invoice_keeps_asset(client):
    """冲红发票时，原发票标记为已冲红，关联固定资产保留"""
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DEL",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商I",
        "seller_name": "供应商I",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DEL",
            "asset_name": "待删除设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200, create_resp.text
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    # 用户先独立录入红字固定资产发票
    red_body = {
        "invoice_no": "FA-DEL-RED",
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_without_tax": -10000,
        "tax_amount": -1300,
        "amount_with_tax": -11300,
        "tax_rate": 0.13,
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-20",
        "related_order_id": asset_id,
        "related_order_type": "fixed_asset",
        "is_red_invoice": True,
        "related_original_invoice_id": invoice_id,
        "certification_status": "n_a",
    }
    red_resp = client.post("/api/invoices", json=red_body, headers={"X-Account-ID": "1"})
    assert red_resp.status_code in (200, 201), red_resp.text
    red_invoice_id = get_entity_id(red_resp.json())

    reverse_resp = client.post(f"/api/invoices/{invoice_id}/reverse",
                               json={"red_invoice_id": red_invoice_id, "reason": "测试冲红"},
                               headers={"X-Account-ID": "1"})
    assert reverse_resp.status_code == 200

    # 冲红后原发票标记为已冲红，红字发票由用户录入
    invoice_list = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_list.status_code == 200
    assert any(i.get("id") == red_invoice_id for i in invoice_list.json()["items"])

    asset_list = client.get("/api/fixed-assets", headers={"X-Account-ID": "1"})
    assert asset_list.status_code == 200
    assets = asset_list.json()["items"]
    assert any(a["id"] == asset_id for a in assets)


# ── Behavior 8: 更新资产原值 → 发票金额自动同步（Medium）──

@pytest.mark.golden
def test_update_asset_syncs_invoice_amount(client):
    """更新资产原值时，关联发票的含税金额自动同步"""
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-SYNC",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商J",
        "seller_name": "供应商J",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-SYNC",
            "asset_name": "同步设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200
    cr_data = _extract_data(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    update_resp = client.put(f"/api/fixed-assets/{asset_id}/with-invoice", json={
        "original_value": 22600, "tax_amount": 2600
    }, headers={"X-Account-ID": "1"})
    assert update_resp.status_code == 200

    asset = update_resp.json()["asset"]
    assert asset["original_value"] == 22600.0

    inv = update_resp.json()["invoice"]
    assert inv["amount_with_tax"] == 22600.0
    assert inv["amount_without_tax"] == 20000.0
    assert inv["tax_amount"] == 2600.0


# ── Behavior 9: 删除资产 → 关联发票清空（Low）──

def test_delete_asset_rejected_with_guidance(client):
    """R2b/D：DELETE /api/fixed-assets/{id} 是死端点，被引导性错误拒绝。

    资产退出走处置流程（POST /api/fixed-assets/{id}/dispose）；本路由平时被
    只读中间件拦下（本文件 autouse fixture 关掉了中间件），函数体只剩一条
    引导性 raise 兜底，不再提供物理删除。
    """
    pid = _create_product(client)
    body = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-CLEAR",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商K",
        "seller_name": "供应商K",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-CLEAR",
            "asset_name": "待清空设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    delete_resp = client.delete(f"/api/fixed-assets/{asset_id}", headers={"X-Account-ID": "1"})
    assert delete_resp.status_code == 422, delete_resp.text
    payload = _extract_data(delete_resp.json())
    err = payload.get("error", payload) if isinstance(payload, dict) else {}
    text = repr(delete_resp.json())
    assert "不支持物理删除" in text or "不支持物理删除" in str(err), text
    assert "dispose" in text or "处置" in text, text

    # 资产未被删除，发票关联未被清空
    invoice_resp = client.get(f"/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_resp.status_code == 200
    invoices = invoice_resp.json()["items"]
    inv = next((i for i in invoices if i["id"] == invoice_id), None)
    assert inv is not None
    assert inv["related_order_id"] == asset_id
    assert inv["related_order_type"] == "fixed_asset"


# ═══════════════════════════════════════════════════════════
# Behavior 9b: 处置资产 → 关联发票引用清空（R2c）
# ═══════════════════════════════════════════════════════════

def test_dispose_asset_clears_invoice_association(client):
    """处置固定资产即清开发票关联：资产退出后原引用悬空，引用清空、发票保留可查。

    清关联逻辑在 FixedAssetEngine.record_disposal（处置是资产退出的唯一入口，
    物理删除已停用）；本测试走 HTTP 处置端点，钉处置回执路径上的联动。
    """
    pid = _create_product(client)
    body = {
        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-DISPOSE",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商R2C",
        "seller_name": "供应商R2C",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-DISPOSE",
            "asset_name": "处置清关联设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }
    create_resp = client.post("/api/invoices/quick", json=body, headers={"X-Account-ID": "1"})
    assert create_resp.status_code == 200, create_resp.text
    cr_data = _extract_data(create_resp.json())
    invoice_id = get_entity_id(create_resp.json())
    asset_id = cr_data["fixed_asset"]["id"]

    dispose_resp = client.post(
        f"/api/fixed-assets/{asset_id}/dispose?disposal_date=2026-12-31&disposal_price=0",
        headers={"X-Account-ID": "1"})
    assert dispose_resp.status_code == 200, dispose_resp.text

    invoice_resp = client.get("/api/invoices", headers={"X-Account-ID": "1"})
    assert invoice_resp.status_code == 200
    invoices = invoice_resp.json()["items"]
    inv = next((i for i in invoices if i["id"] == invoice_id), None)
    assert inv is not None, "处置后发票应保留可查"
    assert inv["related_order_id"] is None, \
        f"处置后发票关联应清空，实际 related_order_id={inv['related_order_id']}"
    assert inv["related_order_type"] is None, \
        f"处置后发票关联类型应清空，实际 related_order_type={inv['related_order_type']}"


# ═══════════════════════════════════════════════════════════
# Behavior 10: 发票金额计算使用 AccountingEngine
# ═══════════════════════════════════════════════════════════

@pytest.mark.golden
def test_invoice_amounts_match_external_input(client):
    """验证发票不含税金额/税额/价税合计与外部输入一致"""
    pid = _create_product(client)

    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FA-INV-ENGINE",
        "direction": "in",
        "invoice_type": "ordinary",
        "tax_rate": 0.13,
        "amount_with_tax": 11300,
        "tax_amount": 1300,
        "counterparty_name": "供应商L",
        "seller_name": "供应商L",
        "buyer_name": "测试公司",
        "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 100, "tax_rate": 0.13}],
        "purchase_order_action": "auto_create",
        "fixed_asset": {
            "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用', "tax_rate": 0, "payment_method": 'company',
            "asset_code": "FA-ENGINE",
            "asset_name": "引擎测试设备",
            "salvage_rate": 0.05,
            "useful_life": 60,
            "start_date": "2026-06-19"
        }
    }, headers={"X-Account-ID": "1"})

    assert response.status_code == 200
    inv = _extract_data(response.json())

    assert Decimal(str(inv["amount_without_tax"])) == Decimal("10000")
    assert Decimal(str(inv["tax_amount"])) == Decimal("1300")
    assert Decimal(str(inv["amount_with_tax"])) == Decimal("11300")


# ═══════════════════════════════════════════════════════════
# #272：固资建卡路径的标签派生与认证结论取值（红线：要么带数据、要么显式报错）
# ═══════════════════════════════════════════════════════════

def _fa_cmd_kwargs(invoice_no, invoice_type="ordinary", **overrides):
    """CreateInvoiceWithFixedAsset 命令层参数（与收件固资分支同形状：无 confirmed_business 时
    认证结论由调用方显式声明）"""
    from decimal import Decimal as _D
    kwargs = dict(
        invoice_no=invoice_no, direction="in", invoice_type=invoice_type,
        tax_rate=_D("0.13"), amount_with_tax=_D("11300"), tax_amount=_D("1300"),
        counterparty_name="测试供应商", seller_name="测试供应商", buyer_name="测试公司",
        issue_date="2026-06-19", start_date="2026-06-19",
        asset_code=f"FA-{invoice_no}", asset_name="测试设备",
        salvage_rate=_D("0.05"), useful_life=60,
        depreciation_method="年限平均法", asset_status="在用",
        items=[],
        certification_status="n_a",
    )
    kwargs.update(overrides)
    return kwargs


def _dispatch_fa(db, **kwargs):
    from commands.base import dispatch
    from commands.orders import CreateInvoiceWithFixedAsset
    return dispatch(CreateInvoiceWithFixedAsset(account_id=1, operator="user", **kwargs), db)


def _blue_original_via_quick(client):
    """经 quick 通道建一张蓝票固资发票，返回 (product_id, invoice_id)"""
    pid = _create_product(client)
    resp = client.post("/api/invoices/quick", json={
        "invoice_no": "FA-272-BLUE",
        "is_red_invoice": False,
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": 11300, "tax_amount": 1300, "tax_rate": 0.13,
        "counterparty_name": "供应商272", "seller_name": "供应商272",
        "buyer_name": "测试公司", "issue_date": "2026-06-19",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": 10000, "tax_rate": 0.13}],
        "fixed_asset": {
            "asset_code": "FA-272-BLUE", "asset_name": "蓝票设备",
            "salvage_rate": 0.05, "useful_life": 60,
            "depreciation_method": "年限平均法", "start_date": "2026-06-19",
        },
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    return pid, get_entity_id(resp.json())


def test_red_positive_amount_on_fixed_asset_path_never_gets_normal(client):
    """红字发票经固资路径不得拿到 normal/not_required：票面不是红字形态即报错，
    不再落一张 normal 标签的红票（T4 报告自证的怪癖，#272 修复）"""
    from errors import BusinessError, ErrorCode
    pid, orig_id = _blue_original_via_quick(client)
    db = TestingSessionLocal()
    try:
        with pytest.raises(BusinessError) as exc:
            _dispatch_fa(db, **_fa_cmd_kwargs(
                "FA-272-REDPOS",
                is_red_invoice=True, related_original_invoice_id=orig_id))
        assert exc.value.code == ErrorCode.INVOICE_FACE_INVALID
        db.rollback()
        # 无错标记录：这张红票根本没建出来
        assert db.query(models.Invoice).filter_by(invoice_no="FA-272-REDPOS").first() is None
    finally:
        db.close()


def test_blue_fixed_asset_path_still_normal_not_required(client):
    """成对用例第二条：蓝票经同一固资路径仍拿到 normal/not_required（证明不是一刀切拒建）"""
    pid, orig_id = _blue_original_via_quick(client)
    db = TestingSessionLocal()
    try:
        inv = db.query(models.Invoice).filter_by(invoice_no="FA-272-BLUE").first()
        assert inv is not None
        assert inv.is_red_invoice is False
        assert inv.change_type_l1 == "normal"
        assert inv.review_status_l1 == "not_required"
        assert inv.certification_status_l3 == "n_a"
    finally:
        db.close()


def test_red_fixed_asset_command_requires_original_at_construction():
    """红字命令缺原票引用在构造期即拒绝，与 CreateInvoice 同一契约"""
    from errors import BusinessError, ErrorCode
    from commands.orders import CreateInvoiceWithFixedAsset
    with pytest.raises(BusinessError) as exc:
        CreateInvoiceWithFixedAsset(
            account_id=1, operator="user",
            **_fa_cmd_kwargs("FA-272-REDNOORIG", is_red_invoice=True))
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


def test_certification_source_missing_raises_instead_of_silent_n_a(client):
    """:821 正靶：无收件确认事实且无显式认证结论 → 报错，不再静默落 n_a、不建记录"""
    from errors import BusinessError, ErrorCode
    pid = _create_product(client)
    db = TestingSessionLocal()
    try:
        kwargs = _fa_cmd_kwargs("FA-272-NOFACT")
        kwargs.pop("certification_status")
        with pytest.raises(BusinessError) as exc:
            _dispatch_fa(db, **kwargs)
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        db.rollback()
        assert db.query(models.Invoice).filter_by(invoice_no="FA-272-NOFACT").first() is None
    finally:
        db.close()


def test_certification_from_confirmed_facts_unchanged(client):
    """键存在且为某值 → 原值不变：收件确认事实派生的 certified/pending/n_a 三档维持既有取值"""
    pid = _create_product(client)
    confirmed_deduct = {
        "input_tax_deducted": True, "input_tax_deduction_date": "2026-06-20",
        "actual_date": "2026-06-19", "amount_with_tax": "11300", "tax_amount": "1300",
    }
    cases = [
        ("FA-272-CERT-A", "special", dict(confirmed_deduct), "certified"),
        ("FA-272-CERT-B", "special", {**confirmed_deduct, "input_tax_deducted": False,
                                      "input_tax_deduction_date": None}, "pending"),
        ("FA-272-CERT-C", "ordinary", dict(confirmed_deduct), "n_a"),
    ]
    db = TestingSessionLocal()
    try:
        for invoice_no, invoice_type, facts, expected in cases:
            kwargs = _fa_cmd_kwargs(invoice_no, invoice_type=invoice_type,
                                    confirmed_business=facts)
            kwargs.pop("certification_status")
            created = _dispatch_fa(db, **kwargs)
            db.commit()
            inv = created["invoice"]
            assert inv.certification_status_l3 == expected, (invoice_no, expected)
        # 显式声明通道（无确认事实）：值原样入库，不被改写
        inv = _dispatch_fa(db, **_fa_cmd_kwargs(
            "FA-272-CERT-D", "special", certification_status="pending"))["invoice"]
        db.commit()
        assert inv.certification_status_l3 == "pending"
    finally:
        db.close()
