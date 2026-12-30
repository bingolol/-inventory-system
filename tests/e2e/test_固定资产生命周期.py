"""固定资产生命周期冒烟（#123 覆盖缺口 1：e2e 补齐）

创建 → 单笔折旧 → 处置 → 列表状态"报废"。
此前固定资产页只有 qiaoyou 回放在 API 层触达 batch-depreciate，
前端视图与生命周期链路无任何测试触碰。
自举与 client fixture 由 tests/e2e/conftest.py 提供（#124 候选 3 收敛）。
"""


def test_fixed_asset_lifecycle_create_depreciate_dispose(client):
    """创建 → 折旧 → 处置 → 状态报废"""
    resp = client.post("/api/fixed-assets", json={
        "accumulated_depreciation": 0, "tax_rate": 0, "payment_method": 'company',
        "asset_code": "FA-LIFE-001", "name": "生命周期测试设备",
        "category": "电子设备", "original_value": "12000.00",
        "salvage_rate": "0.05", "useful_life": 24,
        "depreciation_method": "年限平均法", "start_date": "2026-01-01",
        "status": "在用",
    }, headers=None)
    assert resp.status_code in (200, 201), resp.text
    data = resp.json().get("data") or resp.json()
    asset_id = data.get("entity_id") or data.get("id")

    # 单笔折旧：月折旧 = (12000 − 600) / 24 = 475.00
    dep = client.post(f"/api/fixed-assets/{asset_id}/depreciate?period=2026-01", headers=None)
    assert dep.status_code == 200, dep.text

    listing = client.get("/api/fixed-assets", headers=None).json()["items"]
    target = next(a for a in listing if a["id"] == asset_id)
    assert target["status"] == "在用", "折旧后未处置前应保持在用"

    # 已实际收到处置款：明确本账套银行，避免总账有资金却无银行流水。
    bank = client.post("/api/bank-accounts", json={
        "bank_name": "合成资产处置银行", "account_number": "SYNTH-LIFECYCLE-ASSET", "balance": 0,
    }, headers=None)
    assert bank.status_code == 200, bank.text
    bank_id = bank.json()["id"]
    disp = client.post(f"/api/fixed-assets/{asset_id}/dispose?disposal_date=2026-06-30&disposal_price=1000&bank_account_id={bank_id}", headers=None)
    assert disp.status_code == 200, disp.text
    listing = client.get("/api/fixed-assets", headers=None).json()["items"]
    target = next(a for a in listing if a["id"] == asset_id)
    assert target["status"] == "报废", "处置后状态应为报废"
