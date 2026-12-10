"""压力测试 — 验证 AI 网关中间件栈在高频请求下的正确性与稳定性

测试维度:
  1. 网关拦截吞吐:大量 AI 非规范写请求并发/连续 → 全部 403(无一漏网)
  2. /quick 批量创建:连续创建 N 张发票 → 全部成功,金额计算一致
  3. 中间件栈混合负载:AI/user/GET/POST 混合 → 各自正确分流,无串扰
  4. 网关匹配性能:1000 次路径匹配在合理时间内完成(无 O(n) 退化)

注:本测试用同步顺序模拟"高并发",验证的是正确性 + 无状态泄漏 + 性能基线,
而非真实多线程并发(SQLite + TestClient 不适合真并发,会锁竞争)。
"""
import uuid
from decimal import Decimal
import pytest
from ai_gateway import _match, AI_CAPABILITIES
from factories import ensure_test_product


def _uniq(prefix, i):
    return f"{prefix}-{uuid.uuid4().hex[:6]}-{i}"


@pytest.mark.integration
class TestGatewayThroughput:
    """网关拦截吞吐与正确性"""

    def test_100_consecutive_ai_blocks_all_403(self, client):
        """100 次 AI 非规范写连续请求 → 全部 403,无一漏网"""
        h = {"X-Account-ID": "1", "X-Operator": "ai"}
        codes = []
        for i in range(100):
            r = client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": i}, headers=h)
            codes.append(r.status_code)
        assert all(c == 403 for c in codes), f"有非403: {[c for c in codes if c != 403][:5]}"
        assert len(codes) == 100

    def test_mixed_ai_user_no_cross_contamination(self, client):
        """AI/user 交替请求 → AI 拦截、user 放行,无状态串扰"""
        ai_h = {"X-Account-ID": "1", "X-Operator": "ai"}
        user_h = {"X-Account-ID": "1", "X-Operator": "user"}
        for i in range(20):
            r_ai = client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": i}, headers=ai_h)
            assert r_ai.status_code == 403, f"第{i}轮 AI 应拦截"
            r_user = client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, "x": i}, headers=user_h)
            # 载荷不完整，放行后由业务层拒；钉 422 才能区分「进入业务层」与「网关 403」
            assert r_user.status_code == 422, f"第{i}轮 user 应进入业务层: {r_user.text}"


@pytest.mark.integration
class TestQuickBatchCreate:
    """/quick 批量创建正确性"""

    def test_batch_50_invoices_all_succeed(self, client):
        """连续创建 50 张发票 → 全部成功,金额三件套一致"""
        h = {"X-Account-ID": "1", "X-Operator": "user"}
        pid = ensure_test_product(1)
        ids = []
        for i in range(50):
            r = client.post("/api/invoices/quick", json={

                "certification_status": 'n_a',
                "is_red_invoice": False,
                "invoice_no": _uniq("STRESS-INV", i),
                "direction": "out", "invoice_type": "ordinary",
                "amount_with_tax": "113.00", "tax_rate": "0.13", "tax_amount": "13.00",
                "counterparty_name": "压测客户", "seller_name": "本公司", "buyer_name": "压测客户",
                "issue_date": "2026-06-20",
                "business_date": "2026-06-20",
                "sale_order_action": "auto_create",
                "items": [{"product_id": pid, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}],
            }, headers=h)
            assert r.status_code == 200, f"第{i}张创建失败: {r.text}"
            data = r.json()["data"]
            ids.append(data["id"])
            # 金额三件套一致:113/(1.13)=100, 税额=13, 含税=113
            # docstring 承诺「三件套」，原来只断了两件
            assert Decimal(str(data["amount_without_tax"])) == Decimal("100.00")
            assert Decimal(str(data["tax_amount"])) == Decimal("13.00")
            assert Decimal(str(data["amount_with_tax"])) == Decimal("113.00")
        assert len(set(ids)) == 50, "发票ID应全部唯一"


@pytest.mark.unit
class TestGatewayMatchPerformance:
    """网关路径匹配：批量调用结果稳定（不做耗时断言）。"""

    def test_repeated_matches_are_stable(self):
        """同一组路径重复匹配 1000 轮，结果必须始终一致。

        原用例名 `test_1000_matches_under_50ms` 与断言不符：名字说 50ms，
        断言写 `elapsed < 0.5`（500ms），差一个数量级；
        而且耗时随机器负载漂移，测试规范明确禁止拿它当回归信号。
        改为钉「重复调用结果不变」这一确定性判据。
        """
        expected = [
            _match("POST", "/api/invoices/quick"),
            _match("DELETE", "/api/invoices/123"),
            _match("POST", "/api/products"),
        ]
        for _ in range(1000):
            actual = [
                _match("POST", "/api/invoices/quick"),
                _match("DELETE", "/api/invoices/123"),
                _match("POST", "/api/products"),
            ]
            assert actual == expected, f"重复匹配结果漂移：{actual} != {expected}"

    def test_capabilities_count_stable(self):
        """白名单条目数稳定(防止误删)"""
        assert len(AI_CAPABILITIES) >= 30, f"白名单仅 {len(AI_CAPABILITIES)} 条,疑似被误删"


@pytest.mark.integration
class TestMiddlewareStackMixedLoad:
    """中间件栈混合负载 — 真实分流验证"""

    def test_30_mixed_requests_correct_routing(self, client):
        """30 次混合请求(GET/无头写/AI 写/user 写)全部正确分流。

        边界口径：只允许前端（X-Operator: user）与 MCP 两种操作入口，
        AI 侧 HTTP 写通道已关闭——曾是白名单的 /quick 现在同样 403。
        """
        ai_h = {"X-Account-ID": "1", "X-Operator": "ai"}
        user_h = {"X-Account-ID": "1", "X-Operator": "user"}
        pid = ensure_test_product(1)
        results = {"get": 0, "ai_block": 0, "user_pass": 0}
        for i in range(30):
            # GET 全放行
            r = client.get("/api/invoices?limit=1", headers=ai_h)
            assert r.status_code == 200
            results["get"] += 1
            # AI 写（含曾是白名单的 /quick）→ 一律 403
            r = client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, }, headers=ai_h)
            assert r.status_code == 403
            results["ai_block"] += 1
            r = client.post("/api/invoices/quick", json={
                "certification_status": 'n_a',
                "is_red_invoice": False,
                "invoice_no": _uniq("MX-INV", i), "direction": "out",
                "invoice_type": "ordinary", "amount_with_tax": "113.00",
                "tax_rate": "0.13", "tax_amount": "13.00",
                "counterparty_name": "x", "seller_name": "本公司",
                "buyer_name": "x", "issue_date": "2026-06-20",
                "business_date": "2026-06-20",
                "sale_order_action": "auto_create",
                "items": [{"product_id": pid, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}],
            }, headers=ai_h)
            assert r.status_code == 403, r.text
            results["ai_block"] += 1
            # user 写 → 放行(进入业务层)：载荷不完整 → 业务层 422，不是网关 403
            r = client.post("/api/invoices", json={"certification_status": 'n_a', "is_red_invoice": False, }, headers=user_h)
            assert r.status_code == 422, r.text
            results["user_pass"] += 1
        assert sum(results.values()) == 120
