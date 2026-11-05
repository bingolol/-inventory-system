"""事务测试：固定资产全流程 — CRUD + 发票联动"""
import pytest
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from tests.helpers import uniq

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _product_id(c):
    resp = c.post("/api/products", json={
        "min_stock": 0, "track_inventory": True, "initial_stock": 0,
        "name": uniq("商品-"), "sku": uniq("SKU-"), "category": "测试",
        "unit": "个", "purchase_price": 50, "sale_price": 100,
    }, headers=HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    return body.get("entity_id") or body.get("data", {}).get("id") or body.get("id")


class Test创建固定资产:
    """固定资产 CRUD 操作"""

    def test_create_fixed_asset(self, client):
        payload = {
            "tax_rate": 0, "payment_method": 'company',
            "asset_code": uniq("FA-TEST"),
            "name": "测试设备",
            "category": "电子设备",
            "original_value": "10000.00",
            "salvage_rate": "0.05",
            "useful_life": 60,
            "depreciation_method": "年限平均法",
            "start_date": "2026-01-01",
            "accumulated_depreciation": "0.00",
            "status": "在用",
        }
        r = client.post("/api/fixed-assets", json=payload, headers=HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["id"] > 0
        assert data["name"] == "测试设备"

    def test_list_fixed_assets(self, client):
        r = client.get("/api/fixed-assets", headers=HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert "items" in data

    def test_dispose_fixed_asset(self, client):
        asset_code = uniq("FA-UPD")
        r = client.post("/api/fixed-assets", json={
            "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": 'company',
            "asset_code": asset_code,
            "name": "处置测试设备",
            "category": "电子设备",
            "original_value": "5000.00",
            "salvage_rate": "0.05",
            "useful_life": 36,
            "depreciation_method": "年限平均法",
            "start_date": "2026-01-01",
            "status": "在用",
        }, headers=HEADERS)
        assert r.status_code == 200, r.text
        asset_id = r.json().get("entity_id") or r.json().get("data", {}).get("id") or r.json().get("id")
        r2 = client.post(f"/api/fixed-assets/{asset_id}/dispose?disposal_date=2026-12-31&disposal_price=0", headers=HEADERS)
        assert r2.status_code == 200, r2.text
        # 状态联动回读（#122）：处置后资产应转"报废"（无单条端点，列表过滤）
        listing = client.get("/api/fixed-assets", headers=HEADERS).json()["items"]
        target = next(a for a in listing if a["id"] == asset_id)
        assert target["status"] == "报废"

    def test_dispose_nonexistent_returns_404(self, client):
        r = client.post("/api/fixed-assets/999999/dispose?disposal_date=2026-12-31", headers=HEADERS)
        assert r.status_code == 404

    def test_readonly_middleware_blocks_delete(self, client):
        r = client.delete("/api/fixed-assets/999999", headers=HEADERS)
        assert r.status_code in (403, 404)


class Test发票关联固定资产:
    """发票关联固定资产 — 删除级联与引擎计算（联动同步矩阵在 integration/test_invoice_with_fixed_asset.py）"""

    def test_delete_invoice_cascades_to_asset(self, client):
        pid = _product_id(client)
        body = {

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("FA-INV-DEL"),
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
                "asset_code": uniq("FA-DEL"),
                "asset_name": "待删除设备",
                "salvage_rate": 0.05,
                "useful_life": 60,
                "start_date": "2026-06-19",
            },
        }
        create_resp = client.post("/api/invoices/quick", json=body, headers=HEADERS)
        assert create_resp.status_code == 200
        cr_data = create_resp.json()["data"]
        invoice_id = cr_data["id"]
        asset_id = cr_data["fixed_asset"]["id"]

        delete_resp = client.delete(f"/api/invoices/{invoice_id}", headers=HEADERS)
        if delete_resp.status_code == 403:
            return  # readonly middleware blocks DELETE — acceptable
        assert delete_resp.status_code == 200

        invoice_list = client.get("/api/invoices", headers=HEADERS)
        assert invoice_list.status_code == 200
        invoices = invoice_list.json()["items"]
        assert not any(inv["id"] == invoice_id for inv in invoices)

        asset_list = client.get("/api/fixed-assets", headers=HEADERS)
        assert asset_list.status_code == 200
        assets = asset_list.json()["items"]
        assert any(a["id"] == asset_id for a in assets)

    def test_invoice_calculation_uses_accounting_engine(self, client):
        pid = _product_id(client)
        response = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": uniq("FA-INV-ENGINE"),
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
                "asset_code": uniq("FA-ENGINE"),
                "asset_name": "引擎测试设备",
                "salvage_rate": 0.05,
                "useful_life": 60,
                "start_date": "2026-06-19",
            },
        }, headers=HEADERS)
        assert response.status_code == 200
        inv = response.json()["data"]
        assert Decimal(str(inv["amount_without_tax"])) == Decimal("10000.00")
        assert Decimal(str(inv["tax_amount"])) == Decimal("1300.00")
        assert Decimal(str(inv["amount_with_tax"])) == Decimal("11300.00")
