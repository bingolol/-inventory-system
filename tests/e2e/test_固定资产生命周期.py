"""固定资产生命周期冒烟（#123 覆盖缺口 1：e2e 补齐）

创建 → 单笔折旧 → 处置 → 列表状态"报废"。
此前固定资产页只有 qiaoyou 回放在 API 层触达 batch-depreciate，
前端视图与生命周期链路无任何测试触碰。
"""
import pytest
from test_support.http_client import IsolatedTestClient as TestClient

# 初始化数据库和工作区
import workspace
workspace.ensure_workspace()

import database
from database import init_db, set_maintenance_mode
init_db()

# Ensure Account exists (self-bootstrap for e2e tests)
from datetime import date, datetime
from models import Account, TaxpayerTypeHistory
from crud.base import create_account


def _ensure_account_identity():
    _db2 = database.SessionLocal()
    try:
        account = _db2.query(Account).first()
        if not account:
            create_account(_db2, name="测试账本", code="test", type="company",
                           initial_effective_date=date(2025, 12, 1))
            account = _db2.query(Account).first()
        baseline = _db2.query(TaxpayerTypeHistory).filter(
            TaxpayerTypeHistory.account_id == account.id,
            TaxpayerTypeHistory.effective_date <= date(2025, 12, 1),
            TaxpayerTypeHistory.confirmation_status == "confirmed",
        ).first()
        if not baseline:
            _db2.add(TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3=account.taxpayer_type_l3 or "small_scale",
                effective_period="2025-12", effective_date=date(2025, 12, 1),
                basis="测试基线", confirmation_status="confirmed",
                confirmed_at=datetime(2026, 1, 1),
            ))
        _db2.commit()
    finally:
        _db2.close()


set_maintenance_mode(True)
try:
    _ensure_account_identity()
finally:
    set_maintenance_mode(False)

from main import app

# 获取测试用 account_id
_db = database.SessionLocal()
_account = _db.query(Account).first()
ACCOUNT_ID = _account.id if _account else 1
_db.close()

HEADERS = {"X-Account-ID": str(ACCOUNT_ID), "X-Operator": "user"}


@pytest.fixture(scope="module")
def client():
    """全 module 共享的 TestClient"""
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        _ensure_account_identity()
        yield c


def test_fixed_asset_lifecycle_create_depreciate_dispose(client):
    """创建 → 折旧 → 处置 → 状态报废"""
    resp = client.post("/api/fixed-assets", json={
        "asset_code": "FA-LIFE-001", "name": "生命周期测试设备",
        "category": "电子设备", "original_value": "12000.00",
        "salvage_rate": "0.05", "useful_life": 24,
        "depreciation_method": "年限平均法", "start_date": "2026-01-01",
        "status": "在用",
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    data = resp.json().get("data") or resp.json()
    asset_id = data.get("entity_id") or data.get("id")

    # 单笔折旧：月折旧 = (12000 − 600) / 24 = 475.00
    dep = client.post(f"/api/fixed-assets/{asset_id}/depreciate?period=2026-01", headers=HEADERS)
    assert dep.status_code == 200, dep.text

    listing = client.get("/api/fixed-assets", headers=HEADERS).json()["items"]
    target = next(a for a in listing if a["id"] == asset_id)
    assert target["status"] == "在用", "折旧后未处置前应保持在用"

    # 处置
    disp = client.post(f"/api/fixed-assets/{asset_id}/dispose?disposal_date=2026-06-30&disposal_price=1000", headers=HEADERS)
    assert disp.status_code == 200, disp.text
    listing = client.get("/api/fixed-assets", headers=HEADERS).json()["items"]
    target = next(a for a in listing if a["id"] == asset_id)
    assert target["status"] == "报废", "处置后状态应为报废"
