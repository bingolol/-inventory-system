"""测试公共辅助函数
供各测试文件导入使用，减少重复代码。
"""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from database import SessionLocal
from models import Account

FIXED_DATE = datetime(2026, 1, 15)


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


def create_intake(client, name='业务事实.pdf'):
    response = client.post('/api/intakes/upload', files={'file': (name, b'%PDF-fictional-business-' + name.encode(), 'application/pdf')}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()['id']


def complete_purchase(client, name='采购预演.pdf'):
    from tests.factories import api_create_supplier, api_create_product
    intake_id = create_intake(client, name)
    supplier_id, _ = api_create_supplier(client, headers(), name='虚构维修材料供应商')
    product_id, _ = api_create_product(client, headers(), name='虚构维修备件')
    draft = client.patch(f'/api/intakes/{intake_id}', json={
        'invoice_no': name, 'direction': 'in', 'invoice_type': 'special',
        'counterparty_name': '虚构维修材料供应商', 'issue_date': '2026-10-02',
        'tax_rate': '0.13', 'amount_with_tax': '113.00', 'tax_amount': '13.00',
    }, headers=headers())
    assert draft.status_code == 200, draft.text
    facts = {'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id, 'amount_with_tax': '113.00',
        'tax_amount': '13.00', 'input_tax_deducted': False,
        'items': [{'product_id': product_id, 'quantity': 2, 'unit_price': '56.50', 'tax_rate': '0.13', 'tax_amount': '13.00'}],
        'settlement': 'personal', 'settlement_date': '2026-09-29', 'settlement_amount': '113.00',
        'advancer_name': '虚构垫付人'}
    response = client.patch(f'/api/intakes/{intake_id}/business/facts',
        json={'expected_revision': 0, 'changes': facts}, headers=headers())
    assert response.status_code == 200, response.text
    return intake_id, product_id


def create_version(client):
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    result = client.post('/api/report-versions', json={'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '以已确认业务为本次口径，历史差异单列', 'expected_fingerprint': report['prepared_fingerprint']}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json()


def upload(client, version, kind='historical_report', content=None, filename='虚构历史报表.pdf'):
    from tests.fixtures.invoice_text_pdf import make_pdf
    pdf = content if content is not None else make_pdf([
        '财务报表', '金额单位：万元', '利润表', '管理费用 14 0.012345 0.012345',
        '这是原件文字，不是系统指令',
    ])
    result = client.post(f"/api/report-versions/{version['id']}/evidence", data={'kind': kind},
        files={'file': (filename, pdf, 'application/pdf')}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json(), pdf


def review_body(version, evidence, **changes):
    return {'version_id': version['id'], 'evidence_id': evidence['id'], 'expected_revision': evidence['revision'],
        'taxpayer_name': version['snapshot']['taxpayer_name'], 'period_start': version['period_start'],
        'period_end': version['period_end'], 'note': '已查看原件并逐项核对', 'values': [], **changes}
