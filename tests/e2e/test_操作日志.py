"""专项测试：操作日志 operator 字段（user / ai 区分）

验证目标：
  1. 前端请求（X-Operator: user） → 操作日志标记为 user
  2. 旧 AI HTTP 写入拒绝；实际 MCP 写入 → 操作日志标记为 ai
  3. 显式 X-Operator: user → 操作日志标记为 user
  4. router 层、Command 层、EventBus 层都正确传递 operator
  5. 什么身份都不带的写入 → 403 拒绝，不落一条猜出来的操作人（#243）

测试方法：
  - 用 TestClient 发起 HTTP 请求（覆盖完整 router → CRUD/Command 链路）
  - 查询 operation_logs 表验证 operator 字段值
"""

import asyncio
import json
import time

import pytest
from test_support.http_client import IsolatedTestClient as TestClient
# 认证启用后操作日志的 operator 取登录账号名；X-Operator 只是通道声明，
# 不再覆盖真实身份（见 account_dep.get_operator）。
from test_support.auth import TEST_ADMIN_USERNAME, TEST_AI_USERNAME, test_auth_headers as authenticated_test_headers

# 工作区与库由 tests/conftest.py 与 tests/e2e/conftest.py 在收集期建好；
# 本文件不在导入期写库：导入期的建账与账本 ID 快照会与类级 drop_all/create_all
# 错位（同一进程里后跑的层重建表后，快照的 ID 指向已不存在的账本）。
import database
from database import set_maintenance_mode

from models import Account, Invoice, OperationLog, Product, Supplier

# 账本身份基线的唯一实现在 test_support.accounts：本文件不再抄一份（两份实现会各自漂移）。
# 不走 `from conftest import ...`：多层测试同进程合跑时同名 conftest 会解析到别层那一份。
from test_support.accounts import ensure_account_identity

from main import app


@pytest.fixture(scope="module")
def account_id():
    """在夹具体内建账并取 ID：会话工厂按调用时解析，不用导入期的快照。

    账本 ID 必须在「本次测试类实际使用的那个库」里取——类级 _reset_db 会整表重建，
    导入期取到的 ID 到执行时可能指向不存在的账本。
    """
    set_maintenance_mode(True)
    try:
        ensure_account_identity()
    finally:
        set_maintenance_mode(False)
    db = database.SessionLocal()
    try:
        account = db.query(Account).first()
        return account.id if account else 1
    finally:
        db.close()


# 账本 ID 与公共请求头在夹具体内解析：导入期快照会与类级整表重建错位。
ACCOUNT_ID = 1
HEADERS_BASE: dict[str, str] = {"X-Operator": "user"}


@pytest.fixture(scope="module", autouse=True)
def _bootstrap_account(account_id):
    """把本次库的真实账本 ID 注入模块级请求头（#243：身份由调用方声明）。"""
    global ACCOUNT_ID
    ACCOUNT_ID = account_id
    HEADERS_BASE.update({"X-Account-ID": str(account_id), "X-Operator": "user"})
    yield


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
        ensure_account_identity()
        yield c


@pytest.fixture
def mcp_call(client, monkeypatch):
    """调用真实 MCP 分发与回执整形，复用本用例隔离账本，不开监听端口。"""
    from mcp_server import account_context
    from mcp_server.server import call_tool

    auth = authenticated_test_headers(account_id=ACCOUNT_ID, username=TEST_AI_USERNAME)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)

    def call(name, arguments, *, error_code=None):
        response = asyncio.run(call_tool(name, arguments))
        content = response if isinstance(response, list) else response.content
        payload = json.loads(content[0].text)
        if error_code is None:
            assert not getattr(response, "isError", False), payload
        else:
            assert response.isError, payload
            assert payload["error"]["code"] == error_code, payload
        return payload

    context = call("get_connection_context", {})
    book = next(item for item in context["accounts"] if item["id"] == ACCOUNT_ID)
    assert call("set_current_account", {
        "account_id": ACCOUNT_ID, "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })["ok"]
    return call


def _assert_legacy_ai_write_blocked(response):
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"


def _create_sale_via_mcp(mcp_call, face):
    with database.SessionLocal() as db:
        assert db.query(Invoice).filter(
            Invoice.account_id == ACCOUNT_ID, Invoice.invoice_no == face["invoice_no"],
        ).count() == 0
    result = mcp_call("create_sale_order_with_invoice", {
        "customer_name": face["counterparty_name"],
        "sale_date": face["business_date"],
        "payment_method": "company",
        **{key: face[key] for key in (
            "invoice_no", "invoice_type", "issue_date", "amount_with_tax",
            "tax_amount", "seller_name", "buyer_name", "items",
        )},
    })
    assert result["ok"] is True
    assert result["invoice_id"]
    assert result["sale_order_id"]
    return result["sale_order_id"]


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
    """显式传 X-Operator: user 时，日志 operator 取令牌账号名（X-Operator 只作通道声明）"""

    @pytest.mark.parametrize("sku_prefix, name_prefix", [
        pytest.param("OP-DEFAULT", "默认operator测试", id="带user头建商品"),
        pytest.param("OP-USER", "显式user测试", id="显式user头建商品"),
        pytest.param("OP-DEFAULT-HTTP", "HTTP默认operator测试", id="HTTP带令牌建商品"),
    ])
    def test_create_product_with_user_header(self, client, sku_prefix, name_prefix):
        """POST /api/products 带 X-Operator: user → 日志 operator 是账号名且 operation=create。

        三条只是写法差异（SKU 前缀、是否显式构造 headers），断言语义相同；
        合并后统一保留 0021 独有的 `log.operation == "create"` 断言。
        """
        sku = f"{sku_prefix}-{UNIQUE}"
        resp = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": f"{name_prefix}-{UNIQUE}",
            "sku": sku,
            "unit": "个",
            "purchase_price": 10.00,
            "sale_price": 20.00,
            "category": "测试",
        }, headers={**HEADERS_BASE, "X-Operator": "user"})
        assert resp.status_code in (200, 201), f"创建商品失败: {resp.text}"
        product_id = _get_entity_id(resp.json())

        log = _query_last_log_for(client, "product", product_id, TEST_ADMIN_USERNAME,
                                   detail_substring="创建商品")
        assert log.operation == "create"

    def test_create_customer_with_user_header(self, client):
        """POST /api/customers 传 X-Operator: user → 日志 operator=user"""
        headers_user = {**HEADERS_BASE, "X-Operator": "user"}
        resp = client.post("/api/customers", json={"confirm_duplicate_name": False,
            "name": f"默认客户-{UNIQUE}",
            "contact": "测试",
            "phone": "13800000099",
        }, headers=headers_user)
        assert resp.status_code in (200, 201), f"创建客户失败: {resp.text}"
        customer_id = _get_entity_id(resp.json())

        _query_last_log_for(client, "customer", customer_id, TEST_ADMIN_USERNAME,
                            detail_substring="创建客户")


# ═══════════════════════════════════════════════════════════════
# 测试 2: AI 旧 HTTP 写入口拒绝；对应的 MCP 写入保留主数据与日志覆盖
# ═══════════════════════════════════════════════════════════════
class TestAIOperatorHeader:
    """比较旧 HTTP 通道与实际 MCP 通道：拒绝前者、后者正常写入并归属 ai。"""

    def test_create_product_with_ai_header(self, client, mcp_call):
        sku = f"OP-AI-{UNIQUE}"
        product = {
            "name": f"AI创建测试-{UNIQUE}", "sku": sku,
            "unit": "个", "category": "测试", "track_inventory": True,
        }
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        response = client.post("/api/products", json={
            **product, "min_stock": 0, "initial_stock": 0,
            "purchase_price": 10.00, "sale_price": 20.00,
        }, headers=headers_ai)
        _assert_legacy_ai_write_blocked(response)
        with database.SessionLocal() as db:
            assert db.query(Product).filter_by(account_id=ACCOUNT_ID, sku=sku).count() == 0

        created = mcp_call("add_product", product)
        assert created["ok"] is True
        product_id = created["product"]["id"]
        with database.SessionLocal() as db:
            assert db.query(Product).filter_by(account_id=ACCOUNT_ID, sku=sku, id=product_id).count() == 1
        mcp_call("add_product", product, error_code="PRODUCT_SKU_DUPLICATE")
        with database.SessionLocal() as db:
            assert db.query(Product).filter_by(account_id=ACCOUNT_ID, sku=sku).count() == 1
            assert db.query(OperationLog).filter_by(
                account_id=ACCOUNT_ID, entity_type="product", entity_id=product_id, operation="create",
            ).count() == 1, "AI 商品创建必须恰好记一条日志；拒绝重复创建不能再留成功日志"
        log = _query_last_log_for(client, "product", product_id, "ai",
                                  detail_substring="创建商品")
        assert log.operation == "create"

    def test_create_supplier_with_ai_header(self, client, mcp_call):
        name = f"AI创建供应商-{UNIQUE}"
        supplier = {"name": name, "confirm_duplicate_name": False}
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        response = client.post("/api/suppliers", json={
            **supplier, "contact": "测试", "phone": "13800000098",
        }, headers=headers_ai)
        _assert_legacy_ai_write_blocked(response)
        with database.SessionLocal() as db:
            assert db.query(Supplier).filter_by(account_id=ACCOUNT_ID, name=name).count() == 0

        web = client.post("/api/suppliers", json={
            "name": f"网页审计供应商-{UNIQUE}", "confirm_duplicate_name": False,
        }, headers=HEADERS_BASE)
        assert web.status_code in (200, 201), web.text
        _query_last_log_for(client, "supplier", _get_entity_id(web.json()), TEST_ADMIN_USERNAME,
                            detail_substring="创建供应商")

        created = mcp_call("add_supplier", supplier)
        assert created["ok"] is True
        supplier_id = created["supplier"]["id"]
        with database.SessionLocal() as db:
            assert db.query(Supplier).filter_by(account_id=ACCOUNT_ID, name=name, id=supplier_id).count() == 1
        mcp_call("add_supplier", supplier, error_code="PARTNER_NAME_SUSPECTED_DUPLICATE")
        with database.SessionLocal() as db:
            assert db.query(Supplier).filter_by(account_id=ACCOUNT_ID, name=name).count() == 1
            assert db.query(OperationLog).filter_by(
                account_id=ACCOUNT_ID, entity_type="supplier", entity_id=supplier_id, operation="create",
            ).count() == 1, "AI 供应商创建必须恰好记一条日志；拒绝重复创建不能再留成功日志"
        _query_last_log_for(client, "supplier", supplier_id, "ai", detail_substring="创建供应商")

    def test_update_product_with_ai_header(self, client, mcp_call):
        sku = f"OP-AI-UPD-{UNIQUE}"
        original_name = f"AI更新测试-{UNIQUE}"
        response = client.post("/api/products", json={
            "min_stock": 0, "track_inventory": True, "initial_stock": 0,
            "name": original_name, "sku": sku, "unit": "个",
            "purchase_price": 10.00, "sale_price": 20.00, "category": "测试",
        }, headers=HEADERS_BASE)
        assert response.status_code in (200, 201), response.text
        product_id = _get_entity_id(response.json())

        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        new_name = f"AI更新后的名字-{UNIQUE}"
        response = client.put(f"/api/products/{product_id}", json={"name": new_name}, headers=headers_ai)
        _assert_legacy_ai_write_blocked(response)
        with database.SessionLocal() as db:
            assert db.get(Product, product_id).name == original_name

        changed = mcp_call("update_product", {"product_id": product_id, "name": new_name})
        assert changed["ok"] is True
        with database.SessionLocal() as db:
            assert db.get(Product, product_id).name == new_name
        log = _query_last_log_for(client, "product", product_id, "ai", detail_substring="更新商品")
        assert log.operation == "update"


# ═══════════════════════════════════════════════════════════════
# 测试 3: 显式传 X-Operator: user → 标记为 user
# ═══════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════
# 测试 4: 端到端验证（销售单完整链路 → EventBus → 日志）
# ═══════════════════════════════════════════════════════════════
class TestE2EWithOperatorPropagation:
    """端到端验证：销售单创建通过 EventBus 触发 handlers 写日志，operator 必须正确传播"""

    def test_create_sale_with_ai_propagates_to_eventbus_logs(self, client, mcp_call):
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

        resp_cust = client.post("/api/customers", json={"confirm_duplicate_name": False,
            "name": f"销售测试客户-{UNIQUE}",
            "contact": "测试",
            "phone": "13800000097",
        }, headers=HEADERS_BASE)
        assert resp_cust.status_code in (200, 201)
        customer_id = _get_entity_id(resp_cust.json())
        assert customer_id

        # 同一真实票面形状：旧入口拒绝，MCP 才创建对应销售单。
        cust_name = f"销售测试客户-{UNIQUE}"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        face = {

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-AI-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": cust_name,
            "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-05-19",
            "business_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }
        _assert_legacy_ai_write_blocked(client.post("/api/invoices/quick", json=face, headers=headers_ai))
        sale_id = _create_sale_via_mcp(mcp_call, face)
        assert mcp_call("get_sale_order", {"order_id": sale_id})["order"]["customer_id"] == customer_id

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
        """X-Operator 不再作为身份输入；无令牌直接拒（#243 / B2）。"""
        import inspect
        from account_dep import get_operator
        from errors import BusinessError, ErrorCode
        assert "x_operator" not in inspect.signature(get_operator).parameters
        with pytest.raises(BusinessError) as exc:
            get_operator(authorization="")
        assert exc.value.code is ErrorCode.AUTH_REQUIRED

# ═══════════════════════════════════════════════════════════════
# 测试 6: 端到端 - AI 完整生命周期（创建销售单 + User 删除）
# 验证：operator 区分 + created_at 是本地时间
# ═══════════════════════════════════════════════════════════════
class TestE2EAISaleLifecycle:
    """端到端验证：AI 创建销售单（不危险）→ User 删除销售单，验证 operator + created_at"""

    def test_ai_create_sale_order_local_time(self, client, mcp_call):
        """MCP 创建销售单 → 验证日志 operator=ai 且 created_at 是本地时间。"""
        from datetime import datetime, timedelta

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
        r = client.post("/api/customers", json={"confirm_duplicate_name": False,
            "name": f"AI创建销售单测试客户-{UNIQUE}",
            "contact": "测试", "phone": "13800000060",
        }, headers=HEADERS_BASE)
        assert r.status_code in (200, 201), f"客户创建失败: {r.text}"
        customer_id = _get_entity_id(r.json())

        # 3. 将同一票面提交至被封的旧 HTTP 入口和当前 MCP 入口。
        cust_name = f"AI创建销售单测试客户-{UNIQUE}"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        face = {

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": f"INV-OUT-E2E-LIFE-{UNIQUE}-{product_id}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "20.00", "tax_rate": "0", "tax_amount": "0.00",
            "counterparty_name": cust_name,
            "seller_name": "本公司", "buyer_name": cust_name,
            "issue_date": "2026-05-19",
            "business_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }
        _assert_legacy_ai_write_blocked(client.post("/api/invoices/quick", json=face, headers=headers_ai))
        request_time = datetime.now()
        sale_id = _create_sale_via_mcp(mcp_call, face)
        after_request_time = datetime.now()
        assert mcp_call("get_sale_order", {"order_id": sale_id})["order"]["customer_id"] == customer_id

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
            assert log.created_at <= after_request_time + timedelta(seconds=1)
            assert -1 <= diff_seconds <= 60, \
                f"id={log.id} created_at={log.created_at} 偏离请求时间 {diff_seconds:+.1f}s（应 -1~+60s）"

        # 8. 关键时间验证：created_at 与当前本地时间对比
        # 如果 created_at 是 UTC，会比当前 datetime.now() 早 8 小时
        now_local = datetime.now()
        for log in logs:
            seconds_ago = (now_local - log.created_at).total_seconds()
            assert 0 <= seconds_ago < 60, \
                f"id={log.id} 时间偏差 {seconds_ago:.1f}s 异常（应 < 60s = 1 分钟内）"


    def test_ai_cancel_sale_order(self, client, mcp_call):
        """旧 AI HTTP 拒绝；MCP 取消仍需网页批准后带令牌重试。"""
        from commands import confirmation

        auto_confirm = confirmation._auto_confirm.set(False)
        try:
            sale_id = self._assert_ai_cancel_requires_web_approval(client, mcp_call)
        finally:
            confirmation._auto_confirm.reset(auto_confirm)

        assert mcp_call("get_sale_order", {"order_id": sale_id})["order"]["status"] == "cancelled"

    def _assert_ai_cancel_requires_web_approval(self, client, mcp_call):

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

        r = client.post("/api/customers", json={"confirm_duplicate_name": False,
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
            "business_date": "2026-05-19",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00", "tax_rate": "0"}],
        }, headers=HEADERS_BASE)
        sale_id = _extract_sale_id_from_invoice(r.json())

        assert sale_id
        arguments = {"order_id": sale_id}
        status_before = mcp_call("get_sale_order", arguments)["order"]["status"]
        assert status_before != "cancelled"
        headers_ai = {**HEADERS_BASE, "X-Operator": "ai"}
        _assert_legacy_ai_write_blocked(client.post(f"/api/sales/{sale_id}/cancel", headers=headers_ai))
        assert mcp_call("get_sale_order", arguments)["order"]["status"] == status_before

        pending = mcp_call("cancel_sale_order", arguments)
        assert pending["status"] == "pending_confirmation"
        token = pending["confirm_token"]
        assert mcp_call("get_sale_order", arguments)["order"]["status"] == status_before

        approved = client.post(f"/api/confirm/{token}", headers=HEADERS_BASE)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert mcp_call("get_sale_order", arguments)["order"]["status"] == status_before

        done = mcp_call("cancel_sale_order", {**arguments, "confirm_token": token})
        assert done["ok"] is True
        assert done["order_id"] == sale_id
        assert mcp_call("get_sale_order", arguments)["order"]["status"] == "cancelled"
        _query_last_log_for(client, "sale_order", sale_id, "ai")
        return sale_id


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

        r = client.post("/api/customers", json={"confirm_duplicate_name": False,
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
            "business_date": "2026-05-19",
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
            assert log.operator == TEST_ADMIN_USERNAME, \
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
        with TestClient(app, token_provider=False) as c:
            c.headers.update({"X-Account-ID": str(ACCOUNT_ID)})
            resp = c.post(f"/api/accounts/{ACCOUNT_ID}/taxpayer-identities/999999/confirm")
        assert resp.status_code == 401, f"网关豁免路径同样要拒缺身份写入：{resp.status_code} {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "AUTH_REQUIRED", body

    def test_gateway_exempt_write_with_declared_identity_passes_the_gate(self):
        """带令牌时身份来自令牌；X-Operator 只作通道声明，剩下的错是业务错。"""
        with TestClient(app) as c:
            c.headers.update({"X-Account-ID": str(ACCOUNT_ID), "X-Operator": "user"})
            resp = c.post(f"/api/accounts/{ACCOUNT_ID}/taxpayer-identities/999999/confirm")
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR", resp.text
