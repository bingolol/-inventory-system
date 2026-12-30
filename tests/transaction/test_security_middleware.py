"""双保险安全方案 - 中间件集成测试"""

import sqlite3

import pytest
from test_support.ledger_binding import discovered_test_selection
from test_support.http_client import IsolatedTestClient as TestClient
from database import set_maintenance_mode


@pytest.fixture(scope="module")
def client(bootstrap_db):
    """认证默认开启后，测试身份需要先有账本；空库先由 bootstrap_db 建默认账本。"""
    from main import app
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


_ACCOUNT_CODE = "sec-mw-test"


def _reset_workspace_schema():
    """把测试工作区库复位成"全新库"：整表重建（DDL），不摘真相源防线的触发器。

    对账本流水做 DELETE 会被 T1 的数据库级防线拒绝，那是防线在正常工作；建账语义要的是
    空库，所以走 DDL 摘表再由 init_db 按权威路径重建表、迁移与防线触发器。摘表与重建之间
    异常也必须重建，否则防线会留在缺失状态，同进程后续用例就在无保护库上跑。
    """
    from database import get_engine, init_db
    raw = get_engine().raw_connection()
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        for (table_name,) in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'").fetchall():
            raw.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        raw.commit()
    finally:
        try:
            raw.close()
        finally:
            init_db()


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

    @pytest.mark.parametrize("operator, name, sku", [
        pytest.param("user", "user-prod", "SEC-USER-PROD", id="user"),
        pytest.param("ai", "ai-prod", "SEC-AI-PROD", id="ai"),
    ])
    def test_product_write_uses_the_right_channel(self, client, account_id, operator, name, sku, monkeypatch):
        """网页用户可直接写入；AI 走 MCP，不能靠声明 HTTP 头取得写权限。"""
        from database import SessionLocal
        from mcp_server import account_context, tools
        from models import Product

        product = {"name": name, "sku": sku, "track_inventory": True, "unit": "个"}
        resp = client.post("/api/products", json={
            **product, "min_stock": 0, "initial_stock": 0, "purchase_price": 10, "sale_price": 20,
        }, headers={"X-Operator": operator, "X-Account-ID": str(account_id)})
        if operator == "user":
            assert resp.status_code == 200, resp.text
        else:
            assert resp.status_code == 403, resp.text
            assert resp.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
            with SessionLocal() as db:
                assert db.query(Product).filter_by(account_id=account_id, sku=sku).count() == 0

            monkeypatch.setattr(account_context, "_current_account_id", 0)
            monkeypatch.setattr(account_context, "_current_ledger_uid", None)
            # MCP 与 HTTP 都使用事务夹具已绑定的独立 database.SessionLocal。
            context = tools.get_connection_context({})
            assert any(row["id"] == account_id for row in context["accounts"])
            identity = context["identity"]
            selected = tools.set_current_account(discovered_test_selection(tools, {
                "account_id": account_id, "instance_id": identity["instance_id"],
            }))
            assert selected["ok"] is True
            assert tools.add_product({**product, "category": "测试"})["ok"] is True

        with SessionLocal() as db:
            assert db.query(Product).filter_by(account_id=account_id, sku=sku, name=name).count() == 1

    def test_post_no_operator_blocked(self, client, account_id):
        """无 X-Operator → 网关 403，到不了中间件"""
        # fixture 默认携带 X-Operator，需要临时移除以模拟缺失该头的请求
        saved = client.headers.pop("X-Operator", None)
        try:
            resp = client.post("/api/products", json={
                "min_stock": 0, "track_inventory": True, "initial_stock": 0,
                "name": "noop-prod", "sku": "SEC-NOOP-PROD", "purchase_price": 10, "sale_price": 20, "unit": "个",
            }, headers={"X-Account-ID": str(account_id)})
            assert resp.status_code == 403
        finally:
            if saved is not None:
                client.headers["X-Operator"] = saved

    def test_post_ai_not_whitelisted_blocked(self, client, account_id):
        """X-Operator: ai + 非白名单端点(DELETE bank-accounts) → 403"""
        resp = client.delete("/api/bank-accounts/999", headers={"X-Operator": "ai", "X-Account-ID": str(account_id)})
        assert resp.status_code == 403


class TestBootstrap:
    """3.2 bootstrap API 初始化账本"""

    @pytest.fixture(autouse=True)
    def no_maintenance(self):
        set_maintenance_mode(False)

    def _triggers(self):
        from database import get_engine
        with get_engine().connect() as conn:
            return {row[0] for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}

    def test_bootstrap_init_creates_account(self, client):
        """首次 init 创建账本 + 科目 + 用户"""
        guards_before = self._triggers()
        _reset_workspace_schema()
        # 复位不许把真相源防线一起带走：重建后触发器集合与复位前一致
        # （空库上 DELETE 不会触发 RAISE，行为由 tests/invariants/test_ledger_storage_guards.py 钉住）
        assert self._triggers() == guards_before
        assert "trg_immutable_delete_bank_transactions" in guards_before

        resp = client.post("/api/bootstrap/init", json={
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["account_id"] > 0

    def test_bootstrap_init_idempotent(self, client):
        """重复 init 必须拒绝：库内已有用户/账本时不再是建账入口"""
        resp = client.post("/api/bootstrap/init", json={
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "BOOTSTRAP_ALREADY_INITIALIZED"

    def test_reset_restores_guards_when_drops_fail(self, monkeypatch):
        """复位中途失败也必须把表与真相源防线装回来：防线不能留在被摘掉的状态。"""
        import database
        guards_before = self._triggers()
        engine = database.get_engine()
        real_raw = engine.raw_connection
        dropped = []

        class PartiallyFailing:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def execute(self, sql, *args):
                statement = str(sql)
                if statement.lstrip().upper().startswith("DROP TABLE"):
                    dropped.append(statement)
                    if len(dropped) == 2:
                        raise RuntimeError("模拟复位中途失败")
                return self._inner.execute(sql, *args)

        monkeypatch.setattr(engine, "raw_connection",
                            lambda *a, **kw: PartiallyFailing(real_raw(*a, **kw)))
        try:
            with pytest.raises(RuntimeError, match="模拟复位中途失败"):
                _reset_workspace_schema()
            assert dropped, "注入点必须真的执行过 DROP TABLE，否则这条用例是空跑"
            assert self._triggers() == guards_before
        finally:
            monkeypatch.undo()
            _reset_workspace_schema()

    def test_reset_leaves_row_guards_effective(self):
        """复位后的防线必须实测拦得住，不能只比名字：0 额付款被行级约束触发器中止。"""
        import database
        _reset_workspace_schema()
        insert = ("INSERT INTO payments (account_id, payment_type, source_type, source_id, "
                  "amount_l1, withholding_tax_amount_l1, payment_method, payment_date_l1) "
                  "VALUES (1, 'expense', 'expense', 1, {amount}, 0, 'company', '2026-01-01')")
        raw = database.get_engine().raw_connection()
        try:
            with pytest.raises(sqlite3.IntegrityError, match="付款金额不得为 0"):
                raw.execute(insert.format(amount=0))
            # 反对照：同一个触发器不能把合法付款也拦掉，否则上一条断言是空跑
            raw.execute(insert.format(amount=100))
            raw.commit()
        finally:
            raw.close()
