"""双保险安全方案 - 中间件集成测试"""

import pytest
from test_support.http_client import IsolatedTestClient as TestClient
from database import set_maintenance_mode


@pytest.fixture(scope="module")
def client():
    from main import app
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


_ACCOUNT_CODE = "sec-mw-test"

@pytest.fixture(scope="module")
def account_id(client):
    """创建测试账本（模块级，复用一次）"""
    from database import SessionLocal
    from models import Account
    db = SessionLocal()
    existing = db.query(Account).filter(Account.code == _ACCOUNT_CODE).first()
    db.close()
    if existing:
        return existing.id
    resp = client.post("/api/accounts", json={
        "urban_tax_rate_tier": 'city',
        "name": "sec-mw-test", "type": "company",
        "code": _ACCOUNT_CODE, "taxpayer_type": "small_scale",
    }, headers={"X-Operator": "user"})
    assert resp.status_code == 200
    return resp.json()["id"]


class TestGatewayIntegration:
    """2.1~2.2 Gateway + WritePermission 中间件联动"""

    @pytest.fixture(autouse=True)
    def no_maintenance(self):
        set_maintenance_mode(False)

    def test_get_read_only_ok(self, client):
        """GET 不需要令牌，正常放行"""
        resp = client.get("/api/health")
        assert resp.status_code == 200

    def test_post_user_allowed(self, client, account_id):
        """X-Operator: user → 网关放行 → 中间件给令牌 → 可写"""
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": "user-prod", "purchase_price": 10, "sale_price": 20, "unit": "个",
        }, headers={"X-Operator": "user", "X-Account-ID": str(account_id)})
        assert resp.status_code == 200

    def test_post_no_operator_blocked(self, client, account_id):
        """无 X-Operator → 网关 403，到不了中间件"""
        # fixture 默认携带 X-Operator，需要临时移除以模拟缺失该头的请求
        saved = client.headers.pop("X-Operator", None)
        try:
            resp = client.post("/api/products", json={
                "min_stock": 0, "track_inventory": True, "initial_stock": 0,
                "name": "noop-prod", "purchase_price": 10, "sale_price": 20, "unit": "个",
            }, headers={"X-Account-ID": str(account_id)})
            assert resp.status_code == 403
        finally:
            if saved is not None:
                client.headers["X-Operator"] = saved

    def test_post_ai_whitelisted_allowed(self, client, account_id):
        """X-Operator: ai + 白名单端点 → 可写"""
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": "ai-prod", "purchase_price": 10, "sale_price": 20, "unit": "个",
        }, headers={"X-Operator": "ai", "X-Account-ID": str(account_id)})
        assert resp.status_code == 200

    def test_post_ai_not_whitelisted_blocked(self, client, account_id):
        """X-Operator: ai + 非白名单端点(DELETE bank-accounts) → 403"""
        resp = client.delete("/api/bank-accounts/999", headers={"X-Operator": "ai", "X-Account-ID": str(account_id)})
        assert resp.status_code == 403


class TestBootstrap:
    """3.2 bootstrap API 初始化账本"""

    @pytest.fixture(autouse=True)
    def no_maintenance(self):
        set_maintenance_mode(False)

    def test_bootstrap_init_creates_account(self, client):
        """首次 init 创建账本 + 科目 + 用户"""
        from database import SessionLocal, set_maintenance_mode, get_engine
        from models import Account, User
        set_maintenance_mode(True)
        db = SessionLocal()
        # 先清理所有关联表，避免删 Account 后留下孤儿 Inventory/Product/StockMove 数据
        # 污染后续集成测试（如 AS-03 库存校验因 StockMove 缺失而误报）
        raw = get_engine().raw_connection()
        raw.execute("PRAGMA foreign_keys=OFF")
        existing_tables = {
            row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for tname in ["operation_logs", "cash_flow_transactions", "bank_transactions",
                      "receipts", "payments", "invoice_items", "invoices",
                      "sale_items", "sale_orders", "purchase_items", "purchase_orders",
                      "expenses", "personal_transactions", "opening_balances",
                      "fixed_asset_depreciations", "fixed_assets",
                      "intangible_asset_amortizations", "intangible_assets",
                      "stock_moves", "inventory", "bank_accounts",
                      "account_move_lines", "account_moves",
                      "ledger_account_balances", "ledger_accounts", "ledgers",
                      "products", "suppliers", "customers", "taxpayer_type_histories"]:
            if tname in existing_tables:
                raw.execute(f"DELETE FROM {tname}")
        raw.execute("PRAGMA foreign_keys=ON")
        raw.commit()
        raw.close()
        db.query(User).delete()
        db.query(Account).delete()
        db.commit()
        db.close()
        set_maintenance_mode(False)

        resp = client.post("/api/bootstrap/init")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["account_id"] > 0

    def test_bootstrap_init_idempotent(self, client):
        """重复 init 返回 already"""
        resp = client.post("/api/bootstrap/init")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "already"
