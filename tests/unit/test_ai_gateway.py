"""AI 网关中间件单元测试 — 验证「只允许前端与 MCP」的写入边界

通过最小 ASGI 内层 app + AIGatewayMiddleware 包装，用 TestClient 验证：
- 前端（X-Operator: user）写操作放行
- 无 X-Operator 的写请求 403（curl 直调）
- 任何非 user 的 X-Operator（含 ai）写请求一律 403 —— AI 只能走 MCP
- GET 查询一律放行

不依赖数据库，纯单元测试。
"""
import pytest
from fastapi.testclient import TestClient

from ai_gateway import AIGatewayMiddleware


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
# 曾经的「白名单规范入口」：现在与任何写路径一样，对 AI 一律 403
FORMER_WHITELISTED_WRITES = [
    ("POST", "/api/invoices/quick"),
    ("POST", "/api/products"),
    ("POST", "/api/bank-transactions"),
    ("POST", "/api/personal-advances"),
    ("DELETE", "/api/invoices/123"),
    ("PUT", "/api/inventory/1"),
]


@pytest.mark.unit
class TestFrontendAllowed:
    """前端（X-Operator: user）写操作不受影响"""

    def test_user_write_not_blocked(self, gateway_client):
        r = gateway_client.post("/api/invoices", json={"x": 1},
                                headers={**USER, "Origin": "http://localhost:5173"})
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"

    def test_user_delete_not_blocked(self, gateway_client):
        r = gateway_client.delete("/api/products/9", headers=USER)
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"

    def test_user_response_not_wrapped(self, gateway_client):
        """前端响应保持原样：不套 ok/entity/state_after 外壳。"""
        r = gateway_client.post("/api/products", json={"x": 1}, headers=USER)
        assert r.json() == {"reached": "inner"}

    def test_get_not_blocked(self, gateway_client):
        """GET 查询一律放行（前端与 AI 都不受限）。"""
        r = gateway_client.get("/api/invoices", headers=AI)
        assert r.status_code == 200
        assert r.json()["reached"] == "inner"


@pytest.mark.unit
class TestWriteChannelClosed:
    """AI 侧 HTTP 写通道已关闭：AI 只能走 MCP"""

    def test_no_operator_header_blocked(self):
        """无 X-Operator 头 → 403（curl 直调拦截）"""
        noop = TestClient(AIGatewayMiddleware(_ok_app))
        r = noop.post("/api/invoices/with-fixed-asset", json={"x": 1})
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"

    @pytest.mark.parametrize("method,path", FORMER_WHITELISTED_WRITES)
    def test_ai_write_always_blocked(self, gateway_client, method, path):
        """曾是白名单规范入口的写路径，对 AI 现在同样 403。"""
        r = gateway_client.request(method, path, json={"x": 1}, headers=AI)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"

    def test_ai_unknown_operator_value_blocked(self, gateway_client):
        """不是 user 的任何取值都按 AI 处理，不给"换个名字就放行"的口子。"""
        r = gateway_client.post("/api/products", json={"x": 1},
                                headers={"X-Operator": "system"})
        assert r.status_code == 403

    def test_blocked_response_points_to_mcp(self, gateway_client):
        """光说「不许」不够：必须指明改走 MCP，而不是让 AI 反复重试 HTTP。"""
        r = gateway_client.post("/api/invoices/quick", json={"x": 1}, headers=AI)
        body = r.json()["error"]
        assert "STOP_RETRYING" in body["ai_instruction"]
        assert "MCP" in body["ai_instruction"]
        assert body["data"]["method"] == "POST"
        assert body["data"]["path"] == "/api/invoices/quick"
