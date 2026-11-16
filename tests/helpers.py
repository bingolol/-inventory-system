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


def make_headers(operator="test", account_id="1"):
    """生成标准请求头"""
    return {"X-Account-ID": str(account_id), "X-Operator": operator}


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


# ── 收件箱/报表版本域共享助手（#120 B2：原散在 3 个测试文件中被跨文件 import）──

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
