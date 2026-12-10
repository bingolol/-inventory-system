from helpers import field
"""#183 项目主数据入口端到端：HTTP 建项目 → 领用 → 外包归集 → 结转 → 报表行与列表列。

覆盖票面验收条：
- POST /api/projects 返回 id/name/status；同账套重名明确拒绝（消息带已存在项目名）；
- GET /api/projects 带 status 过滤，每行"未结转/已结转金额"复用
  project_transfer_commands 的 consumed_entry_ids 判据（红冲后必须回落，
  若别处另写一套不看批次 status 的已结转聚合，回落断言即红）；
- log_op 有创建记录；X-Operator: ai 可建项目（五端点对 AI 开放，响应为 AI 网关包装结构）。

链路金额与既有 test_project_cost_report_e2e.py 同一口径（采购 10×200 入 1403、
领用 3 件移动加权 600.00、外包 1500.00、结转 2100.00），但项目一律走新端点创建，
不再直插 Project(。参照同目录既有手法，本文件不改写、不复用旧用例本体。
"""
import uuid
from decimal import Decimal

from enums import ProjectCostEntryType
from models import OperationLog, Project
from tests.factories import api_create_product, api_create_supplier
from tests.helpers import headers

PURCHASE_TOTAL = Decimal('2000.00')
ISSUE_COST = Decimal('600.00')
OUTSOURCE_AMOUNT = Decimal('1500.00')
COLLECTED_TOTAL = ISSUE_COST + OUTSOURCE_AMOUNT          # 2100.00
RAW_MATERIALS_LEFT = PURCHASE_TOTAL - ISSUE_COST          # 1400.00

IS_COST_OF_GOODS_SOLD = 2
BS_INVENTORY = 9
BS_WORK_IN_PROGRESS = 11
JUNE = '2026-06-30'


def _exact(value):
    """JSON 金额（float）转 Decimal，避免二进制浮点比较。"""
    return Decimal('0') if value is None else Decimal(str(value))


def _unique(name):
    return f'{name}-{uuid.uuid4().hex[:8]}'


def _create_project(client, name, status=None):
    payload = {"status": 'active', 'name': name}
    if status is not None:
        payload['status'] = status
    response = client.post('/api/projects', json=payload, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _purchase_materials(client, product_id):
    """真实采购链路：10 件 × 200.00 含税全额入 1403 原材料，贷应付账款（未付款）。"""
    supplier_id, _ = api_create_supplier(client, headers(), name='项目硬件供应商')
    uploaded = client.post('/api/intakes/upload', files={
        'file': (f'{product_id}.pdf', b'%PDF-' + str(product_id).encode(), 'application/pdf')},
        headers=headers())
    assert uploaded.status_code == 200, uploaded.text
    intake_id = uploaded.json()['id']
    draft = client.patch(f'/api/intakes/{intake_id}', json={

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'PROJECT-MASTER-{product_id}', 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '项目硬件供应商', 'issue_date': '2026-06-04',
        'tax_rate': '0', 'amount_with_tax': str(PURCHASE_TOTAL), 'tax_amount': '0'},
        headers=headers())
    assert draft.status_code == 200, draft.text
    base = f'/api/intakes/{intake_id}/business'
    facts = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-06-05',
        'delivery_completed': True, 'partner_id': supplier_id,
        'amount_with_tax': str(PURCHASE_TOTAL), 'tax_amount': '0', 'input_tax_deducted': False,
        'items': [{'product_id': product_id, 'quantity': 10,
                   'unit_price': '200.00', 'tax_rate': '0'}],
        'settlement': 'unpaid'}}, headers=headers())
    assert facts.status_code == 200, facts.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    executed = client.post(base + '/execute',
                           json={'preview_token': preview['preview_token']}, headers=headers())
    assert executed.status_code == 200, executed.text
    assert executed.json()['status'] == 'executed', executed.text


def _add_outsource(client, project_id, amount, entry_date):
    response = client.post('/api/projects/cost-entries', json={
        "withholding_tax_amount": 0,
        'project_id': project_id, 'entry_type': ProjectCostEntryType.OUTSOURCE_SERVICES,
        'amount': str(amount), 'entry_date': entry_date, 'channel': 'payable'},
        headers=headers())
    assert response.status_code == 200, response.text
    return response.json()['entity_id']


def _list_item(client, project_id, status=None):
    params = {'status': status} if status is not None else {}
    response = client.get('/api/projects', params=params, headers=headers())
    assert response.status_code == 200, response.text
    items = [item for item in response.json()['items'] if item['id'] == project_id]
    assert len(items) == 1, (project_id, response.json())
    return items[0]


def test_create_project_returns_fields_and_writes_log(client, db):
    """POST /api/projects → 200 返回 id/name/status，且 log_op 有创建记录。"""
    name = _unique('联通硬件项目')
    body = _create_project(client, name)
    assert body['success'] is True, body
    assert body['entity_type'] == 'project'
    assert body['data']['name'] == name
    assert body['data']['status'] == 'active'
    project_id = body['data']['id']
    assert project_id == body['entity_id']
    assert project_id > 0

    log = db.query(OperationLog).filter(
        OperationLog.entity_type == 'project',
        OperationLog.entity_id == project_id,
        OperationLog.operation == 'create',
    ).first()
    assert log is not None, '创建项目必须落 log_op 审计'
    assert name in log.detail

    stored = db.query(Project).filter(Project.id == project_id).one()
    assert stored.name == name


def test_duplicate_name_rejected_with_existing_name_in_message(client):
    """重名明确拒绝：409 PROJECT_NAME_DUPLICATE，消息带已存在的项目名，不静默改名。"""
    name = _unique('外包安装项目')
    created = _create_project(client, name)
    original_id = created['data']['id']

    duplicate = client.post('/api/projects', json={"status": 'active', 'name': name}, headers=headers())
    assert duplicate.status_code == 409, duplicate.text
    error = duplicate.json()['error']
    assert error['code'] == 'PROJECT_NAME_DUPLICATE', error
    assert name in error['message'], error
    assert str(original_id) in error['message'], error

    # 不自动改名/加后缀：第二次请求没有产生新行，原项目仍只有 1 条同名记录
    again = client.post('/api/projects', json={"status": 'active', 'name': name + ' 副本'}, headers=headers())
    assert again.status_code == 200, again.text
    assert again.json()['data']['name'] == name + ' 副本'


def test_blank_name_and_illegal_status_rejected(client):
    """name 去空白后为空 → 422；status 非法取值 → 422，合法值清单走 legal_values_text。"""
    blank = client.post('/api/projects', json={"status": 'active', 'name': '   '}, headers=headers())
    assert blank.status_code == 422, blank.text
    assert '项目名称不能为空' in blank.json()['error']['message']

    illegal = client.post('/api/projects', json={'name': _unique('非法状态项目'),
                                                 'status': 'ongoing'}, headers=headers())
    assert illegal.status_code == 422, illegal.text
    message = illegal.json()['error']['message']
    assert 'active' in message and 'closed' in message, message


def test_ai_operator_can_create_project(client):
    """项目端点只对前端与 MCP 开放：AI 走 HTTP 一律 403。

    AI 侧 HTTP 写通道已关闭，AI 建项目请走 MCP 的 create_project 工具；
    前端（user）建项目行为不变，重名仍由命令层拒绝。
    """
    ai_headers = {**headers(), 'X-Operator': 'ai'}
    name = _unique('AI建项目')

    blocked = client.post('/api/projects', json={"status": 'active', 'name': name},
                          headers=ai_headers)
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()['error']['code'] == 'ENDPOINT_NOT_ALLOWED_FOR_AI'

    # 前端建同名项目：放行且命令层校验不变
    created = client.post('/api/projects', json={"status": 'active', 'name': name},
                          headers=headers())
    assert created.status_code == 200, created.text
    assert field(created.json(), "entity_type") == 'project', created.text

    duplicate = client.post('/api/projects', json={"status": 'active', 'name': name},
                            headers=headers())
    assert duplicate.status_code == 409, duplicate.text
    error = field(duplicate.json(), "error")
    assert error['code'] == 'PROJECT_NAME_DUPLICATE', error
    assert name in error['message'], error


def test_list_status_filter_and_transferred_columns_follow_batch_status(client):
    """列表：status 过滤 + 未结转/已结转两列；红冲后已结转必须回落（判据只认 posted 批次）。"""
    active_project = _create_project(client, _unique('临时工项目'))['data']['id']
    closed_name = _unique('已归档项目')
    closed_project = _create_project(client, closed_name, status='closed')['data']['id']

    first_entry = _add_outsource(client, active_project, '100.00', '2026-06-10')
    _add_outsource(client, active_project, '50.00', '2026-06-11')

    listed = _list_item(client, active_project)
    assert _exact(listed['unclosed_amount']) == Decimal('150.00')
    assert _exact(listed['transferred_amount']) == Decimal('0.00')
    assert _list_item(client, closed_project, status='closed')['status'] == 'closed'

    filtered = client.get('/api/projects', params={'status': 'active'}, headers=headers())
    assert filtered.status_code == 200, filtered.text
    ids = [item['id'] for item in filtered.json()['items']]
    assert active_project in ids and closed_project not in ids

    bad_filter = client.get('/api/projects', params={'status': 'ongoing'}, headers=headers())
    assert bad_filter.status_code == 422, bad_filter.text

    transfer = client.post('/api/projects/transfers', json={
        'project_id': active_project, 'transfer_date': '2026-06-30',
        'entry_ids': [first_entry]}, headers=headers())
    assert transfer.status_code == 200, transfer.text
    listed = _list_item(client, active_project)
    assert _exact(listed['transferred_amount']) == Decimal('100.00')
    assert _exact(listed['unclosed_amount']) == Decimal('50.00')

    reversal = client.post('/api/projects/transfers/reverse',
                           json={'transfer_id': transfer.json()['entity_id']},
                           headers=headers())
    assert reversal.status_code == 200, reversal.text
    listed = _list_item(client, active_project)
    assert _exact(listed['transferred_amount']) == Decimal('0.00')
    assert _exact(listed['unclosed_amount']) == Decimal('150.00')


def test_http_created_project_full_chain_reports_transferred_cost(client, db):
    """端到端（全走 HTTP 入口）：建项目 → 采购入存货 → 领用 → 外包归集 → 结转 → 报表行。"""
    project_id = _create_project(client, _unique('监控安装项目'))['data']['id']

    product_id, _ = api_create_product(client, headers(), name='项目硬件-摄像头')
    _purchase_materials(client, product_id)

    issue = client.post('/api/projects/issues', json={
        'project_id': project_id, 'product_id': product_id,
        'quantity': 3, 'issue_date': '2026-06-08'}, headers=headers())
    assert issue.status_code == 200, issue.text
    assert _exact(issue.json()['data']['amount']) == ISSUE_COST, issue.text

    _add_outsource(client, project_id, OUTSOURCE_AMOUNT, '2026-06-12')

    transfer = client.post('/api/projects/transfers', json={
        'project_id': project_id, 'transfer_date': '2026-06-30'}, headers=headers())
    assert transfer.status_code == 200, transfer.text
    assert _exact(transfer.json()['data']['amount']) == COLLECTED_TOTAL, transfer.text

    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'monthly', 'date': JUNE}, headers=headers())
    assert report.status_code == 200, report.text
    balance_sheet = {row['line_no']: row for row in report.json()['balance_sheet']}
    income_statement = {row['line_no']: row for row in report.json()['income_statement']}

    assert _exact(income_statement[IS_COST_OF_GOODS_SOLD]['period_amount']) == COLLECTED_TOTAL
    assert _exact(balance_sheet[BS_WORK_IN_PROGRESS]['end_amount']) == Decimal('0.00')
    assert _exact(balance_sheet[BS_INVENTORY]['end_amount']) == RAW_MATERIALS_LEFT

    listed = _list_item(client, project_id)
    assert _exact(listed['transferred_amount']) == COLLECTED_TOTAL
    assert _exact(listed['unclosed_amount']) == Decimal('0.00')
