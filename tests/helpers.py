"""测试公共辅助函数
供各测试文件导入使用，减少重复代码。
"""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from database import SessionLocal
from models import Account

FIXED_DATE = datetime(2026, 1, 15)

# 用户可见的业务指引文案（payable_status.py:201 的 details 前缀）。
# 多处断言引用同一常量：文案调整时只改这里，不必满仓找字面量。
PAID_IN_FULL_HINT = "该单据已付清，剩余应付 0 元"


def make_headers(operator="user", account_id="1"):
    """生成标准请求头。

    系统只接受两种操作入口：前端（X-Operator: user）与 MCP（不走 HTTP）。
    测试默认用 user：业务层身份来自 Bearer 令牌，X-Operator 只声明通道。
    """
    return {"X-Account-ID": str(account_id), "X-Operator": operator}


def unwrap(resp_json):
    """取响应正文，兼容「前端原样」与「旧 AI 包装外壳」两种形状。

    旧测试用 "test" 身份时会被网关当成 AI，响应套上 {"ok","entity",...} 外壳。
    测试不该依赖某一种形状：有 entity 就剥壳，没有就原样返回。
    """
    if isinstance(resp_json, dict) and isinstance(resp_json.get("entity"), dict):
        return resp_json["entity"]
    return resp_json


def field(resp_json, *path, default=None):
    """按路径取字段，自动剥掉可能存在的 AI 包装外壳。

    用法：field(r.json(), "entity_id") / field(r.json(), "data", "id")
    """
    node = unwrap(resp_json)
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def extract_data(resp_json):
    """从 AI Gateway / OperationResult 响应中提取 data 字段"""
    if isinstance(resp_json, dict):
        if "entity" in resp_json and isinstance(resp_json.get("entity"), dict):
            ent = resp_json["entity"]
            if "data" in ent:
                return ent["data"]
        if "data" in resp_json:
            return resp_json["data"]
    return resp_json


def add_order_action(payload, *, product_id=None, account_id=None):
    """给手工建票 payload 补上建单动作与单行明细。

    蓝票没有明细行时，auto_create 会以 ORDER_EMPTY_ITEMS 拒绝；所以按票面金额
    造一行（数量 1、不含税单价＝票面不含税）。红票不改。
    """
    if payload.get("is_red_invoice"):
        return payload
    direction = payload.get("direction")
    if direction not in ("in", "out"):
        return payload
    gross = Decimal(str(payload["amount_with_tax"]))
    tax = Decimal(str(payload["tax_amount"]))
    net = payload.get("amount_without_tax")
    net = Decimal(str(net)) if net is not None else gross - tax
    rate = payload.get("tax_rate")
    if rate is None:
        rate = (tax / net) if net else Decimal("0")
    if product_id is None:
        from factories import ensure_test_product  # 避免 helpers ↔ factories 循环导入
        product_id = ensure_test_product(account_id or get_account_id())
    payload.setdefault("items", [{
        "product_id": product_id,
        "quantity": 1,
        "unit_price": str(net),
        "tax_rate": str(rate),
        "tax_amount": str(tax),
        "amount_with_tax": str(gross),
    }])
    key = "sale_order_action" if direction == "out" else "purchase_order_action"
    payload.setdefault(key, "auto_create")
    return payload


def order_lines(*, amount_with_tax, tax_amount, tax_rate=None, direction="in",
                product_id=None):
    """按票面金额造一行明细 + 对应方向的建单动作（收件确认入账用）。

    收件草稿不存订单关系，入账时必须显式告诉系统这张蓝票怎么落到订单上。
    """
    payload = add_order_action({
        "direction": direction,
        "amount_with_tax": amount_with_tax,
        "tax_amount": tax_amount,
        "tax_rate": tax_rate,
    }, product_id=product_id)
    key = "sale_order_action" if direction == "out" else "purchase_order_action"
    return {"items": payload["items"], key: payload[key]}


def get_stock(client, product_id, headers=None, page_size=500):
    """获取指定商品当前库存量"""
    h = headers or make_headers()
    resp = client.get("/api/inventory", params={"page": 1, "page_size": page_size}, headers=h)
    assert resp.status_code == 200, f"获取库存失败: {resp.text}"
    for item in resp.json().get("items", []):
        if item.get("product_id") == product_id:
            return item.get("quantity", 0)
    return 0


def round2(v):
    """Decimal 两位小数四舍五入"""
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_entity_id(resp_json):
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


def uniq(prefix):
    """生成唯一标识前缀（基于当前时间，保证并发安全）"""
    return f"{prefix}-{datetime.now().strftime('%H%M%S%f')}"


def get_account_id():
    """获取第一个账本 ID"""
    db = SessionLocal()
    try:
        acc = db.query(Account).first()
        return acc.id if acc else 1
    finally:
        db.close()


# ── 收件箱/报表版本域共享助手（跨测试文件共用）──

def headers(account_id=None):
    """user 操作者请求头；account_id 缺省取第一个账本"""
    return make_headers(operator='user', account_id=account_id or get_account_id())

def assert_trace_equation(row_amount, components):
    """等式：组成项合计 + 未解释差额 = 行金额；缺组成项时差额如实为整行。

    两个报表装配用例文件原先各抄一份逐字相同的实现，
    漂移会造成「同一条等式两个口径」，收到这里。
    """
    from decimal import Decimal

    from services.report_assembly import trace_balance
    from utils import Q2, _d

    difference, coverage = trace_balance(row_amount, components)
    total = sum((_d(item["amount"]) for item in components), Decimal("0"))
    if row_amount is None:
        assert difference is None
    else:
        assert (total + difference).quantize(Q2) == _d(row_amount).quantize(Q2)
    return difference, coverage


def assert_component_field_set(components):
    """组成项字段集合锁：所有行次口径都经同一批装配器，不出现手抄的新结构。"""
    from services.report_assembly import (
        COMPONENT_FIELDS, COMPONENT_OPTIONAL_FIELDS,
    )

    for item in components:
        assert COMPONENT_FIELDS <= set(item), item
        assert set(item) <= COMPONENT_FIELDS | COMPONENT_OPTIONAL_FIELDS, item


def assert_tools_registered(tools, names):
    """MCP 工具必须同时登记在 TOOL_TEMPLATES（契约）与 TOOL_HANDLERS（实现）。

    缺任一处就不会被 tools/list 暴露。返回缺失项清单（空 = 全部登记），
    由调用方显式断言——测试正文必须自带判据，不能只靠辅助函数里的隐式断言。
    断言正文只此一份（护栏 G-27 拦跨文件重复用例）。
    """
    templates = {template["name"] for template in tools.TOOL_TEMPLATES}
    missing_templates = [name for name in names if name not in templates]
    missing_handlers = [name for name in names if name not in tools.TOOL_HANDLERS]
    return {"missing_templates": missing_templates, "missing_handlers": missing_handlers}


def undescribed_schema_properties(schema, defs=None, prefix="", depth=0):
    """列出 JSON Schema 中没有说明的参数路径（含 $ref 与内联对象展开）。

    agent 只能读工具契约，不能读源码；没说明的参数就是契约缺口。
    返回空列表表示每个参数都有 description，调用方显式断言。
    """
    defs = schema.get("$defs", {}) if defs is None else defs
    missing = []
    if depth > 10:
        return missing
    for name, prop in (schema.get("properties") or {}).items():
        path = prefix + name
        if "$ref" in prop:
            missing += undescribed_schema_properties(
                defs[prop["$ref"].split("/")[-1]], defs, path + ".", depth + 1)
            continue
        if not str(prop.get("description") or "").strip():
            missing.append(path)
        missing += _nested_undescribed(prop, defs, path + ".", depth)
    return missing


def _nested_undescribed(prop, defs, prefix, depth):
    missing = []
    for key in ("anyOf", "oneOf", "allOf"):
        subs = prop.get(key) or []
        for sub in subs:
            if "$ref" in sub:
                missing += undescribed_schema_properties(
                    defs[sub["$ref"].split("/")[-1]], defs, prefix, depth + 1)
            elif isinstance(sub, dict):
                missing += undescribed_schema_properties(sub, defs, prefix, depth + 1)
    items = prop.get("items")
    if isinstance(items, dict):
        if "$ref" in items:
            missing += undescribed_schema_properties(
                defs[items["$ref"].split("/")[-1]], defs, prefix, depth + 1)
        else:
            missing += undescribed_schema_properties(items, defs, prefix, depth + 1)
    if isinstance(prop.get("properties"), dict):
        missing += undescribed_schema_properties(prop, defs, prefix, depth + 1)
    return missing


def guarded_test_engine(db):
    """Exercise runtime SQL guards, never the separate unguarded fixture engine."""
    import database
    from pathlib import Path
    from sqlalchemy import event

    engine = database.get_engine()
    assert Path(engine.url.database).samefile(Path(db.get_bind().url.database))
    assert event.contains(engine, "before_execute", database._guard_execute)
    assert event.contains(engine, "before_cursor_execute", database._guard_control_cursor)
    return engine
