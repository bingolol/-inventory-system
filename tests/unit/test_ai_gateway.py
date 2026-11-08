"""AI 网关中间件单元测试 — 验证白名单拦截行为

通过最小 ASGI 内层 app + AIGatewayMiddleware 包装，用 TestClient 验证
"AI 写操作命中非规范接口 → 403；前端/GET 全放行"的核心行为。
不依赖数据库，纯单元测试。
"""
import json
import pytest
from fastapi.testclient import TestClient

import ai_gateway
from ai_gateway import AIGatewayMiddleware, AI_CAPABILITIES, Capability, _suggest


# ── 最小 ASGI 内层 app：收到请求返回 200 + 标记，证明"未被网关拦截" ──
async def _ok_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
        return
    if scope["type"] != "http":
        return
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [[b"content-type", b"application/json"]],
    })
    await send({
        "type": "http.response.body",
        "body": b'{"reached":"inner"}',
    })


@pytest.fixture
def gateway_client():
    """仅包装 AIGatewayMiddleware 的 TestClient（无 DB、无其他中间件）"""
    with TestClient(AIGatewayMiddleware(_ok_app)) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


AI = {"X-Operator": "ai"}
USER = {"X-Operator": "user"}


@pytest.mark.unit
class TestAIGatewayAllows:
    """放行场景：前端请求、GET、规范写接口应全部到达内层 app"""

    def test_user_write_not_blocked(self, gateway_client):
        """前端(user)有 Origin 头 → 放行"""
        r = gateway_client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": 1}, headers={**USER, "Origin": "http://localhost:5173"})
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"

    def test_no_operator_header_blocked(self, gateway_client):
        """无 X-Operator 头 → 走白名单校验 → /api/invoices/with-fixed-asset 不在白名单 → 403"""
        # 默认 gateway_client fixture 带 X-Operator:user，因此单独创建无头 client
        from fastapi.testclient import TestClient
        from ai_gateway import AIGatewayMiddleware
        noop = TestClient(AIGatewayMiddleware(_ok_app))
        r = noop.post("/api/invoices/with-fixed-asset", json={"x": 1})
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"

    def test_ai_get_not_blocked(self, gateway_client):
        """AI 的 GET 请求 → 查询全部放行"""
        r = gateway_client.get("/api/invoices", headers=AI)
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"

    def test_ai_post_canonical_quick_wrapped(self, gateway_client):
        """AI POST /api/invoices/quick（规范入口）→ 响应被包装"""
        r = gateway_client.post("/api/invoices/quick", json={"is_red_invoice": False, "x": 1}, headers=AI)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["entity"] == {"reached": "inner"}
        assert body["operation"] == "created"
        assert body["idempotent"] is False
        assert body["state_after"] == {}

    def test_ai_delete_canonical_wrapped(self, gateway_client):
        """AI DELETE /api/invoices/{id}（白名单）→ 响应被包装"""
        r = gateway_client.delete("/api/invoices/123", headers=AI)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["entity"] == {"reached": "inner"}
        assert body["operation"] == "deleted"

    def test_ai_post_products_canonical_wrapped(self, gateway_client):
        """AI POST /api/products（白名单）→ 响应被包装"""
        r = gateway_client.post("/api/products", json={"unit": '个', "min_stock": 0, "track_inventory": True, "initial_stock": 0, "x": 1}, headers=AI)
        assert r.status_code == 200
        body = r.json()
        assert body["entity"] == {"reached": "inner"}
        assert body["operation"] == "created"

    def test_ai_post_bank_transactions_wrapped(self, gateway_client):
        """AI POST /api/bank-transactions（白名单，bigboss 2026-11-08 开放）→ 响应被包装"""
        r = gateway_client.post("/api/bank-transactions", json={"bank_account_id": 1, "transaction_type": 'inflow', "amount": 100, "transaction_date": '2026-11-08T00:00:00', "x": 1}, headers=AI)
        assert r.status_code == 200
        body = r.json()
        assert body["entity"] == {"reached": "inner"}
        assert body["operation"] == "created"


class TestStateAfterExtraction:
    """验证中间件从 OperationResult 的 changes 提取 state_after"""

    async def _op_result_app(self, scope, receive, send):
        """模拟返回 OperationResult 格式的 inner app"""
        if scope["type"] != "http":
            return await _ok_app(scope, receive, send)
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [[b"content-type", b"application/json"]],
        })
        await send({
            "type": "http.response.body",
            "body": json.dumps({
                "success": True,
                "operation": "create",
                "entity_type": "sale_order",
                "entity_id": 5,
                "summary": "销售单创建成功",
                "changes": {
                    "inventory": [{"product_id": 1, "quantity": 95}],
                    "receivable": {"amount": 11300, "customer_id": 2},
                },
                "ai_hint": "下一步：确认收款",
                "data": {"id": 5, "order_no": "XS2026-0001", "total_price": 11300},
            }).encode(),
        })

    @pytest.fixture
    def op_client(self):
        with TestClient(AIGatewayMiddleware(self._op_result_app)) as c:
            yield c

    def test_state_after_from_changes(self, op_client):
        # 销售直接创建已停用；用同一批 canonical 的发票入口验证 AI 响应包装
        r = op_client.post("/api/invoices/quick", json={"x": 1}, headers=AI)
        body = r.json()
        assert body["state_after"]["inventory"] == [{"product_id": 1, "quantity": 95}]
        assert body["state_after"]["receivable"]["amount"] == 11300
        assert body["entity"]["data"]["order_no"] == "XS2026-0001"
        assert "changes" not in body["entity"]

    def test_ai_infrastructure_path_skipped(self, gateway_client):
        """AI POST /api/accounts（基础设施白名单前缀）→ 放行"""
        r = gateway_client.post("/api/accounts", json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', "x": 1}, headers=AI)
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"


@pytest.mark.unit
class TestAIGatewayBlocks:
    """拦截场景：AI 命中非规范写接口 → 403 + ai_instruction 指明替代"""

    def test_ai_post_base_invoice_blocked(self, gateway_client):
        """AI POST /api/invoices（非规范，应走 /quick）→ 403"""
        r = gateway_client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": 1}, headers=AI)
        assert r.status_code == 403
        body = r.json()
        assert body["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
        assert "STOP_RETRYING" in body["error"]["ai_instruction"]

    def test_blocked_suggests_quick_for_invoices(self, gateway_client):
        """发票变体被拦截时，ai_instruction 应指明 /quick 规范替代"""
        r = gateway_client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": 1}, headers=AI)
        suggestion = r.json()["error"]["ai_instruction"]
        assert "/api/invoices/quick" in suggestion

    def test_ai_post_with_fixed_asset_variant_blocked(self, gateway_client):
        """AI POST /api/invoices/with-fixed-asset（已删变体）→ 403（网关先于路由拦截）"""
        r = gateway_client.post("/api/invoices/with-fixed-asset", json={"x": 1}, headers=AI)
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"

    def test_ai_put_with_fixed_asset_variant_blocked(self, gateway_client):
        """AI PUT /api/invoices/{id}/with-fixed-asset（已删变体）→ 403"""
        r = gateway_client.put("/api/invoices/1/with-fixed-asset", json={"x": 1}, headers=AI)
        assert r.status_code == 403

    def test_ai_delete_with_fixed_asset_variant_blocked(self, gateway_client):
        """AI DELETE /api/invoices/{id}/with-fixed-asset（已删变体）→ 403"""
        r = gateway_client.delete("/api/invoices/1/with-fixed-asset", headers=AI)
        assert r.status_code == 403

    def test_ai_post_upload_not_whitelisted(self, gateway_client):
        """AI POST /api/invoices/upload（移出白名单，AI 应走 /quick）→ 403"""
        r = gateway_client.post("/api/invoices/upload", json={"x": 1}, headers=AI)
        assert r.status_code == 403

    def test_ai_unknown_write_blocked(self, gateway_client):
        """AI POST 不存在的写接口 → 403（网关先于 404 路由）"""
        r = gateway_client.post("/api/invoices/some-unknown-variant", json={"x": 1}, headers=AI)
        assert r.status_code == 403

    def test_blocked_response_shape(self, gateway_client):
        """403 响应体结构含 data.suggested_endpoint"""
        r = gateway_client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": 1}, headers=AI)
        data = r.json()["error"]["data"]
        assert data["method"] == "POST"
        assert data["path"] == "/api/invoices"
        assert "suggested_endpoint" in data

    def test_blocked_subpath_gets_working_suggestion(self, gateway_client):
        """未登记子路径被拦 → ai_instruction 给同族可用规范端点（前缀只拼一次斜杠）"""
        r = gateway_client.post("/api/projects/manage/1", json={"x": 1}, headers=AI)
        assert r.status_code == 403
        instruction = r.json()["error"]["ai_instruction"]
        assert "可用规范接口" in instruction
        assert "POST /api/projects" in instruction


@pytest.mark.unit
class TestSuggest:
    """_suggest 替代提示：同前缀候选只拼一次斜杠，且只列 canonical=True 的条目"""

    def test_suggest_same_prefix_lists_canonical_family(self):
        """/api/projects 族已开放，同族候选不再因前缀拼接落空"""
        suggestion = _suggest("POST", "/api/projects/manage/1")
        assert suggestion is not None
        assert "POST /api/projects" in suggestion

    def test_suggest_excludes_registered_but_closed_entries(self, monkeypatch):
        """canonical=False 的登记条目不得进入可用规范接口，否则提示自相矛盾"""
        fake = list(AI_CAPABILITIES) + [
            Capability("POST", "/api/locked-things", "登记未开放", canonical=False, replaces=[]),
        ]
        monkeypatch.setattr(ai_gateway, "AI_CAPABILITIES", fake)
        assert _suggest("POST", "/api/locked-things") is None

    def test_suggest_unknown_prefix_returns_none(self):
        """无同前缀规范接口 → None，提示回落到能力发现接口"""
        assert _suggest("POST", "/api/nothing-here") is None
