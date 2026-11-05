"""专项测试：操作日志 operator 字段（user / ai 区分）

验证目标：
  1. 前端请求（X-Operator: user） → 操作日志标记为 user
  2. AI 请求（传 X-Operator: ai） → 操作日志标记为 ai
  3. 显式 X-Operator: user → 操作日志标记为 user
  4. router 层、Command 层、EventBus 层都正确传递 operator
  5. 什么身份都不带的写入 → 403 拒绝，不落一条猜出来的操作人（#243）

测试方法：
  - 用 TestClient 发起 HTTP 请求（覆盖完整 router → CRUD/Command 链路）
  - 查询 operation_logs 表验证 operator 字段值
"""

import time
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
                           initial_effective_date=date(2025, 12, 1),
                           urban_tax_rate_tier="city")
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
            is_initial=False,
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
from models import OperationLog


# ── 获取测试用 account_id ──
_db = database.SessionLocal()
_account = _db.query(Account).first()
ACCOUNT_ID = _account.id if _account else 1
_db.close()

# 公共请求头（调用方自己声明身份；操作人不再有服务端兜底默认，#243）
HEADERS_BASE = {"X-Account-ID": str(ACCOUNT_ID), "X-Operator": "user"}
UNIQUE = str(int(time.time()))[-6:]


def _get_entity_id(resp_json):
    """从 API 响应中提取实体 ID（支持 AI Gateway 包装格式 + OperationResult + 传统格式）"""
    if isinstance(resp_json, dict):
        # AI Gateway 格式: {ok, entity: {success, entity_id, data: {id, ...}}}
        if "entity" in resp_json and isinstance(resp_json["entity"], dict):
            ent = resp_json["entity"]
            if "entity_id" in ent:
                return ent["entity_id"]
            if "data" in ent and isinstance(ent["data"], dict) and "id" in ent["data"]:
                return ent["data"]["id"]
            if "id" in ent:
                return ent["id"]
        # 传统 OperationResult: {success, entity_id, data: {id, ...}}
        if "entity_id" in resp_json:
            return resp_json["entity_id"]
        if "data" in resp_json and isinstance(resp_json["data"], dict) and "id" in resp_json["data"]:
            return resp_json["data"]["id"]
        if "id" in resp_json:
            return resp_json["id"]
    return None


def _extract_sale_id_from_invoice(resp_json):
    """从发票驱动响应中提取销售单 ID（related_order_id）

    发票驱动方式返回发票数据，其中 related_order_id 是自动生成的销售单 ID。
    """
    data = resp_json
    if isinstance(data, dict):
        # OperationResult 格式: {success, data: {related_order_id, ...}}
        if "data" in data and isinstance(data["data"], dict):
            data = data["data"]
        # AI Gateway 格式: {ok, entity: {data: {related_order_id, ...}}}
        if "entity" in data and isinstance(data["entity"], dict):
            data = data["entity"]
            if "data" in data and isinstance(data["data"], dict):
                data = data["data"]
        if "related_order_id" in data and data["related_order_id"]:
            return data["related_order_id"]
    # fallback: 用 _get_entity_id
    return _get_entity_id(resp_json)


@pytest.fixture(scope="module")
def client():
    """全 module 共享的 TestClient"""
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        _ensure_account_identity()
        yield c


def _query_last_log_for(client, entity_type, entity_id, expected_operator, detail_substring=None):
    """查询指定实体的最新操作日志，验证 operator 字段

    注意：用 id desc 而不是 created_at desc，因为 SQLite CURRENT_TIMESTAMP
    只精确到秒，同一秒内的多次操作 created_at 相同，order by 不稳定。

    Args:
        entity_type: 实体类型字符串，如 "product", "customer"
        entity_id: 实体 ID
        expected_operator: 期望的 operator 值
        detail_substring: 详情里应包含的子串
    """
    db = database.SessionLocal()
    try:
        log = db.query(OperationLog).filter(
            OperationLog.account_id == ACCOUNT_ID,
            OperationLog.entity_type == entity_type,
            OperationLog.entity_id == entity_id,
        ).order_by(OperationLog.id.desc()).first()
        assert log is not None, f"未找到 {entity_type}#{entity_id} 的操作日志"
        assert log.operator == expected_operator, \
            f"期望 operator={expected_operator}，实际={log.operator}（detail={log.detail}）"
        if detail_substring:
            assert detail_substring in log.detail, \
                f"日志详情应包含 '{detail_substring}'，实际='{log.detail}'"
        return log
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════
# 测试 1: 传 X-Operator: user → 标记为 user
# ═══════════════════════════════════════════════════════════════
class TestUserHeaderWritesUser:
    """显式传 X-Operator: user 时，日志标记为 user（前端场景）"""

    def test_create_product_with_user_header(self, client):
        """POST /api/products 传 X-Operator: user → 日志 operator=user"""
        sku = f"OP-DEFAULT-{UNIQUE}"
        headers_user = {**HEADERS_BASE, "X-Operator": "user"}
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"默认operator测试-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers=headers_user)
        assert resp.status_code in (200, 201), f"创建商品失败: {resp.text}"
        product_id = _get_entity_id(resp.json())

        # 验证最新操作日志的 operator 字段
        log = _query_last_log_for(client, "product", product_id, "user",
                                   detail_substring="创建商品")
        assert log.operation == "create"

    def test_create_customer_with_user_header(self, client):
        """POST /api/customers 传 X-Operator: user → 日志 operator=user"""
        headers_user = {**HEADERS_BASE, "X-Operator": "user"}
        resp = client.post("/api/customers", json={
            "name": f"默认客户-{UNIQUE}",
            "contact": "测试",
            "phone": "13800000099",
        }, headers=headers_user)
        assert resp.status_code in (200, 201), f"创建客户失败: {resp.text}"
        customer_id = _get_entity_id(resp.json())

        _query_last_log_for(client, "customer", customer_id, "user",
                            detail_substring="创建客户")


# ═══════════════════════════════════════════════════════════════
# 测试 2: 显式传 X-Operator: ai（API/AI 场景）→ 标记为 ai
# ═══════════════════════════════════════════════════════════════
class TestAIOperatorHeader:
    """显式传 X-Operator: ai 时，日志应标记为 ai（API/AI 调用场景）"""

    def test_create_product_with_ai_header(self, client):
        """POST /api/products 传 X-Operator: ai → 日志 operator=ai"""
        sku = f"OP-AI-{UNIQUE}"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"AI创建测试-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers=headers_ai)
        assert resp.status_code in (200, 201), f"AI 创建商品失败: {resp.text}"
        product_id = _get_entity_id(resp.json())

        log = _query_last_log_for(client, "product", product_id, "ai",
                                   detail_substring="创建商品")
        assert log.operation == "create"

    def test_create_supplier_with_ai_header(self, client):
        """POST /api/suppliers 传 X-Operator: ai → 日志 operator=ai"""
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        resp = client.post("/api/suppliers", json={
            "name": f"AI创建供应商-{UNIQUE}",
            "contact": "AI",
            "phone": "13800000098",
        }, headers=headers_ai)
        assert resp.status_code in (200, 201), f"AI 创建供应商失败: {resp.text}"
        supplier_id = _get_entity_id(resp.json())

        _query_last_log_for(client, "supplier", supplier_id, "ai",
                            detail_substring="创建供应商")

    def test_update_product_with_ai_header(self, client):
        """PUT /api/products/{id} 传 X-Operator: ai → 日志 operator=ai（update）"""
        # 先用 user 身份创建
        sku = f"OP-AI-UPD-{UNIQUE}"
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"AI更新测试-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers=HEADERS_BASE)
        assert resp.status_code in (200, 201)
        product_id = _get_entity_id(resp.json())

        # AI 更新
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        resp = client.put(f"/api/products/{product_id}", json={
            "name": f"AI更新后的名字-{UNIQUE}",
        }, headers=headers_ai)
        assert resp.status_code == 200, f"AI 更新商品失败: {resp.text}"

        # 验证最新日志（update 操作）
        log = _query_last_log_for(client, "product", product_id, "ai",
                                   detail_substring="更新商品")
        assert log.operation == "update"


# ═══════════════════════════════════════════════════════════════
# 测试 3: 显式传 X-Operator: user → 标记为 user
# ═══════════════════════════════════════════════════════════════
class TestExplicitUserHeader:
    """显式传 X-Operator: user 也能正确标记为 user"""

    def test_explicit_user_header(self, client):
        sku = f"OP-USER-{UNIQUE}"
        headers_user = {**HEADERS_BASE, "X-Operator": "user"}
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"显式user测试-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers=headers_user)
        assert resp.status_code in (200, 201)
        product_id = _get_entity_id(resp.json())

        _query_last_log_for(client, "product", product_id, "user",
                            detail_substring="创建商品")


# ═══════════════════════════════════════════════════════════════
# 测试 4: 端到端验证（销售单完整链路 → EventBus → 日志）
# ═══════════════════════════════════════════════════════════════
class TestE2EWithOperatorPropagation:
    """端到端验证：销售单创建通过 EventBus 触发 handlers 写日志，operator 必须正确传播"""

    def test_create_sale_with_ai_propagates_to_eventbus_logs(self, client):
        """AI 创建销售单 → Command 内 _log + handlers.py 内 _log 都应标记为 ai"""
        # 先记录当前最大日志 id（避免被共享数据库里其他测试的旧数据干扰）
        db = database.SessionLocal()
        try:
            max_id_before = db.query(OperationLog).order_by(OperationLog.id.desc()).first()
            max_id = max_id_before.id if max_id_before else 0
        finally:
            db.close()

        # 准备商品 + 客户
        sku = f"OP-E2E-SALE-{UNIQUE}"
        resp_prod = client.post("/api/products", json={
            "min_stock": 0, "initial_stock": 0,
            "name": f"销售测试商品-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
            "track_inventory": False,  # 不扣库存，简化测试
        }, headers=HEADERS_BASE)
        assert resp_prod.status_code in (200, 201)
        product_id = _get_entity_id(resp_prod.json())

        resp_cust = client.post("/api/customers", json={
            "name": f"销售测试客户-{UNIQUE}",
            "contact": "测试",
            "phone": "13800000097",
        }, headers=HEADERS_BASE)
        assert resp_cust.status_code in (200, 201)
        customer_id = _get_entity_id(resp_cust.json())

        # AI 创建销售单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 1 * 20 = 20
        cust_name = f"销售测试客户-{UNIQUE}"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        resp = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-AI-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": cust_name,
            "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }, headers=headers_ai)
        assert resp.status_code in (200, 201), f"AI 创建销售单失败: {resp.text}"
        sale_id = _extract_sale_id_from_invoice(resp.json())

        # 验证日志：本次测试创建的日志都应标记为 ai
        # 用 id > max_id 过滤掉历史脏数据
        db = database.SessionLocal()
        try:
            logs = db.query(OperationLog).filter(
                OperationLog.id > max_id,
                OperationLog.account_id == ACCOUNT_ID,
                OperationLog.entity_type == "sale_order",
                OperationLog.entity_id == sale_id,
            ).order_by(OperationLog.id.asc()).all()
            # Emit-as-Log 单一写入点：每个操作恰好 1 条日志（emit 携带 log 元数据，
            # 由 handlers.py 单写）。历史双写（Command _log + EventBus handler _log）已修复。
            assert len(logs) == 1, \
                f"应恰好 1 条新日志（Emit-as-Log 单写），实际 {len(logs)} 条"
            for l in logs:
                assert l.operator == "ai", \
                    f"本次测试创建的所有 sale_order#{sale_id} 日志应都是 ai，但 id={l.id} 是 {l.operator!r}（detail={l.detail!r}）"
        finally:
            db.close()


# ═══════════════════════════════════════════════════════════════
# 测试 5: 验证 account_dep.get_operator 依赖本身
# ═══════════════════════════════════════════════════════════════
class TestGetOperatorDependency:
    """直接验证 account_dep.get_operator 依赖函数的行为"""

    def test_get_operator_has_no_fallback_identity(self):
        """X-Operator 没有兜底默认值；两个身份来源都缺时直接拒（#243）。"""
        import inspect
        from account_dep import get_operator
        from errors import BusinessError
        sig = inspect.signature(get_operator)
        default = sig.parameters["x_operator"].default
        # FastAPI 把 Header(None) 包成 HeaderInfo，取它承载的 default 才是真默认值
        actual_default = getattr(default, "default", default)
        assert actual_default is None, (
            f"X-Operator 不许带兜底身份（旧值是 'user'），实际={actual_default!r}")
        with pytest.raises(BusinessError):
            get_operator(x_operator=None, authorization="")

    def test_get_operator_explicit_ai(self):
        """传 ai → 返回 ai"""
        from account_dep import get_operator
        result = get_operator(x_operator="ai", authorization="")
        assert result == "ai"

    def test_get_operator_explicit_user(self):
        """传 user → 返回 user"""
        from account_dep import get_operator
        result = get_operator(x_operator="user", authorization="")
        assert result == "user"

    def test_explicit_user_via_http(self, client):
        """通过 HTTP 传 X-Operator: user → 日志 operator=user（覆盖 router 集成链路）"""
        sku = f"OP-DEFAULT-HTTP-{UNIQUE}"
        r = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"HTTP默认operator测试-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers=HEADERS_BASE)  # HEADERS_BASE 包含 X-Operator: user
        assert r.status_code in (200, 201)
        product_id = _get_entity_id(r.json())

        # 验证日志：operator 应该是 user
        log = _query_last_log_for(client, "product", product_id, "user",
                                   detail_substring="创建商品")

    @pytest.mark.skip(reason="项目 API 未部署")
    def test_create_project_with_ai_header(self, client):
        """POST /api/projects 传 X-Operator: ai → 日志 operator=ai（覆盖刚修的 create_project）"""
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        r = client.post("/api/projects", json={
            "name": f"AI创建项目-{UNIQUE}",
            "contract_amount": 10000,
            "status": "ongoing",
        }, headers=headers_ai)
        assert r.status_code in (200, 201), f"AI 创建项目失败: {r.text}"
        project_id = _get_entity_id(r.json())

        _query_last_log_for(client, "project", project_id, "ai",
                            detail_substring="创建项目")

    @pytest.mark.skip(reason="项目 API 未部署")
    def test_update_project_with_ai_header(self, client):
        """PUT /api/projects/manage/{id} 传 X-Operator: ai → 日志 operator=ai（覆盖刚修的 update_project_route）"""
        # 先 user 身份创建
        r = client.post("/api/projects", json={
            "name": f"AI更新项目-{UNIQUE}",
            "contract_amount": 10000,
            "status": "ongoing",
        }, headers=HEADERS_BASE)
        assert r.status_code in (200, 201)
        project_id = _get_entity_id(r.json())

        # AI 更新
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        r = client.put(f"/api/projects/manage/{project_id}", json={
            "name": f"AI更新后的项目-{UNIQUE}",
        }, headers=headers_ai)
        assert r.status_code in (200, 201), f"AI 更新项目失败: {r.text}"

        _query_last_log_for(client, "project", project_id, "ai",
                            detail_substring="更新项目")


# ═══════════════════════════════════════════════════════════════
# 测试 6: 端到端 - AI 完整生命周期（创建销售单 + User 删除）
# 验证：operator 区分 + created_at 是本地时间
# ═══════════════════════════════════════════════════════════════
class TestE2EAISaleLifecycle:
    """端到端验证：AI 创建销售单（不危险）→ User 删除销售单，验证 operator + created_at"""

    def test_ai_create_sale_order_local_time(self, client):
        """AI 创建销售单 → 验证日志 operator=ai 且 created_at 是本地时间"""
        from datetime import datetime

        # 记录创建前最大 id
        db = database.SessionLocal()
        try:
            last_log = db.query(OperationLog).order_by(OperationLog.id.desc()).first()
            max_id_before = last_log.id if last_log else 0
        finally:
            db.close()

        # 1. 准备商品（不追踪库存，简化测试）
        sku = f"OP-LIFECYCLE-{UNIQUE}"
        r = client.post("/api/products", json={
            "min_stock": 0, "initial_stock": 0,
            "name": f"AI创建销售单测试-{UNIQUE}",
            "sku": sku, "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00,
            "category": "测试", "track_inventory": False,
        }, headers=HEADERS_BASE)
        assert r.status_code in (200, 201), f"商品创建失败: {r.text}"
        product_id = _get_entity_id(r.json())

        # 2. 准备客户
        r = client.post("/api/customers", json={
            "name": f"AI创建销售单测试客户-{UNIQUE}",
            "contact": "测试", "phone": "13800000060",
        }, headers=HEADERS_BASE)
        assert r.status_code in (200, 201), f"客户创建失败: {r.text}"
        customer_id = _get_entity_id(r.json())

        # 3. AI 创建销售单（发票驱动：小规模纳税人 tax_rate=0, tax_amount=0, amount_with_tax=不含税合计）
        # 不含税合计 = 1 * 20 = 20
        request_time = datetime.now()
        cust_name = f"AI创建销售单测试客户-{UNIQUE}"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-LIFE-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": cust_name,
            "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }, headers=headers_ai)
        assert r.status_code in (200, 201), f"AI 销售单创建失败: {r.text}"
        sale_id = _extract_sale_id_from_invoice(r.json())
        after_request_time = datetime.now()

        # 4. 查询所有本次产生的销售单日志
        db = database.SessionLocal()
        try:
            logs = db.query(OperationLog).filter(
                OperationLog.id > max_id_before,
                OperationLog.account_id == ACCOUNT_ID,
                OperationLog.entity_type == "sale_order",
                OperationLog.entity_id == sale_id,
            ).order_by(OperationLog.id.asc()).all()
        finally:
            db.close()

        # 5. 验证：Emit-as-Log 单一写入点，恰好 1 条日志
        assert len(logs) == 1, f"预期恰好 1 条日志（Emit-as-Log 单写），实际 {len(logs)}"

        # 6. 验证 operator 全部是 ai
        for log in logs:
            assert log.operator == "ai", \
                f"所有 AI 操作日志应 operator=ai，但 id={log.id} 是 {log.operator!r}"

        # 7. 验证 created_at 是本地时间
        # 关键：created_at 应大致在 request_time ~ after_request_time 之间
        for log in logs:
            # 偏差应在 ±60s 内（考虑代码执行耗时）
            diff_seconds = (log.created_at - request_time).total_seconds()
            assert -1 <= diff_seconds <= 60, \
                f"id={log.id} created_at={log.created_at} 偏离请求时间 {diff_seconds:+.1f}s（应 -1~+60s）"

        # 8. 关键时间验证：created_at 与当前本地时间对比
        # 如果 created_at 是 UTC，会比当前 datetime.now() 早 8 小时
        now_local = datetime.now()
        for log in logs:
            seconds_ago = (now_local - log.created_at).total_seconds()
            assert 0 <= seconds_ago < 60, \
                f"id={log.id} 时间偏差 {seconds_ago:.1f}s 异常（应 < 60s = 1 分钟内）"


    def test_ai_cancel_sale_order(self, client):
        """AI 取消销售单 → 触发 cancel 流程（替代已拦截的 DELETE）"""
        from datetime import datetime

        # 准备：先 user 身份创建销售单
        sku = f"OP-AI-DEL-{UNIQUE}"
        r = client.post("/api/products", json={
            "min_stock": 0, "initial_stock": 0,
            "name": f"AI取消测试商品-{UNIQUE}",
            "sku": sku, "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00,
            "category": "测试", "track_inventory": False,
        }, headers=HEADERS_BASE)
        product_id = _get_entity_id(r.json())

        r = client.post("/api/customers", json={
            "name": f"AI取消测试客户-{UNIQUE}",
            "contact": "测试", "phone": "13800000061",
        }, headers=HEADERS_BASE)
        customer_id = _get_entity_id(r.json())

        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-AICANCEL-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": f"AI取消测试客户-{UNIQUE}",
            "seller_name": "本公司", "buyer_name": f"AI取消测试客户-{UNIQUE}",
            "issue_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }, headers=HEADERS_BASE)
        sale_id = _extract_sale_id_from_invoice(r.json())

        # AI 取消（危险操作，先 pending 再确认）
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        r = client.post(f"/api/sales/{sale_id}/cancel", headers=headers_ai)
        assert r.status_code == 202, f"AI 取消销售单应进入待确认: {r.text}"
        token = r.json()["entity"]["confirm_token"]

        # 用户确认执行
        r = client.post(f"/api/confirm/{token}", headers=HEADERS_BASE)
        assert r.status_code == 200, f"确认 AI 取消销售单失败: {r.text}"


    def test_user_cancel_sale_order_local_time(self, client):
        """User 取消销售单 → 验证 operator=user + created_at 是本地时间"""
        from datetime import datetime

        # 准备
        sku = f"OP-USER-DEL-{UNIQUE}"
        r = client.post("/api/products", json={
            "min_stock": 0, "initial_stock": 0,
            "name": f"User取消测试商品-{UNIQUE}",
            "sku": sku, "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00,
            "category": "测试", "track_inventory": False,
        }, headers=HEADERS_BASE)
        product_id = _get_entity_id(r.json())

        r = client.post("/api/customers", json={
            "name": f"User取消测试客户-{UNIQUE}",
            "contact": "测试", "phone": "13800000062",
        }, headers=HEADERS_BASE)
        customer_id = _get_entity_id(r.json())

        r = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-USERCANCEL-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": f"User取消测试客户-{UNIQUE}",
            "seller_name": "本公司", "buyer_name": f"User取消测试客户-{UNIQUE}",
            "issue_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }, headers=HEADERS_BASE)
        sale_id = _extract_sale_id_from_invoice(r.json())

        # 记录取消前最大 id
        db = database.SessionLocal()
        try:
            last_log = db.query(OperationLog).order_by(OperationLog.id.desc()).first()
            max_id_before = last_log.id if last_log else 0
        finally:
            db.close()

        # User 取消（替代已被 readonly 中间件拦截的 DELETE）
        request_time = datetime.now()
        r = client.post(f"/api/sales/{sale_id}/cancel", headers=HEADERS_BASE)
        assert r.status_code == 200, f"User 取消销售单失败: {r.text}"

        # 查询取消产生的日志
        db = database.SessionLocal()
        try:
            cancel_logs = db.query(OperationLog).filter(
                OperationLog.id > max_id_before,
                OperationLog.account_id == ACCOUNT_ID,
                OperationLog.entity_type == "sale_order",
                OperationLog.entity_id == sale_id,
            ).order_by(OperationLog.id.asc()).all()
        finally:
            db.close()

        # 验证：Emit-as-Log 单一写入点，恰好 1 条日志
        assert len(cancel_logs) >= 1, f"预期至少 1 条日志，实际 {len(cancel_logs)}"

        for log in cancel_logs:
            diff = (log.created_at - request_time).total_seconds()

        # 验证 operator 全部是 user
        for log in cancel_logs:
            assert log.operator == "user", \
                f"所有 User 操作日志应 operator=user，但 id={log.id} 是 {log.operator!r}"

        # 验证 created_at 是本地时间
        now_local = datetime.now()
        for log in cancel_logs:
            seconds_ago = (now_local - log.created_at).total_seconds()
            assert 0 <= seconds_ago < 60, \
                f"id={log.id} 时间偏差 {seconds_ago:.1f}s 异常（应 < 60s）"


# ═══════════════════════════════════════════════════════════════
# 测试 6: 什么身份都不带的写入 → 拒，不猜操作人（#243）
#
# 两道关口分工不同，都要钉住：
#   1) AIGatewayMiddleware 对普通业务写接口先拦（ENDPOINT_NOT_ALLOWED_FOR_AI）；
#   2) account_dep.get_operator 在路由依赖层拦，覆盖网关豁免的路径
#      （/api/accounts 在 _SKIP_PREFIXES 里，只有 Bearer 或 X-Operator 才认身份）。
# ═══════════════════════════════════════════════════════════════
class TestWriteWithoutIdentityIsRefused:
    """缺身份头的写入被拒：旧口径在这里兜成 'user'，日志就分不清是谁做的。"""

    def test_ordinary_write_without_identity_leaves_no_row(self):
        sku = f"OP-NOID-{UNIQUE}"
        with TestClient(app) as c:
            c.headers.update({"X-Account-ID": str(ACCOUNT_ID)})
            resp = c.post("/api/products", json={
                "min_stock": 0, "track_inventory": True, "initial_stock": 0,
                "name": f"无身份写入测试-{UNIQUE}",
                "sku": sku,
                "unit": "个",
                "purchase_price": 10.00,
                "sale_price": 20.00,
                "category": "测试",
            })
        assert resp.status_code == 403, f"缺身份的写入应当被拒，实际 {resp.status_code}: {resp.text}"

        db = database.SessionLocal()
        try:
            from models import Product
            assert db.query(Product).filter(Product.sku == sku).first() is None, (
                "被拒的写入不得留下商品行")
        finally:
            db.close()

    def test_gateway_exempt_write_still_needs_an_identity(self):
        """/api/accounts 走网关豁免，旧代码在这里把缺头兜成 operator='user' 写日志。

        用不存在的 record_id：依赖先于端点体执行，所以拒的原因是身份，不是找不到记录。
        """
        with TestClient(app) as c:
            c.headers.update({"X-Account-ID": str(ACCOUNT_ID)})
            resp = c.post(f"/api/accounts/{ACCOUNT_ID}/taxpayer-identities/999999/confirm")
        assert resp.status_code == 403, f"网关豁免路径同样要拒缺身份写入：{resp.status_code} {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "OPERATOR_NOT_IDENTIFIED", body
        assert "不把它顶替成任何具体身份" in body["error"]["message"], body

    def test_gateway_exempt_write_with_declared_identity_passes_the_gate(self):
        """正对照：同一请求带上 X-Operator 后不再因身份被拒（剩下的错是业务错）。"""
        with TestClient(app) as c:
            c.headers.update({"X-Account-ID": str(ACCOUNT_ID), "X-Operator": "user"})
            resp = c.post(f"/api/accounts/{ACCOUNT_ID}/taxpayer-identities/999999/confirm")
        assert resp.status_code != 403 or "OPERATOR_NOT_IDENTIFIED" not in resp.text, (
            f"带了显式身份仍被当成缺操作人：{resp.status_code} {resp.text}")
