"""公开接口验证待办随业务变化，测试全局引导先建立隔离工作区。"""
import uuid

import pytest
from datetime import date, timedelta

from test_support.ledger_binding import discovered_test_selection
import pytest

from factories import api_create_product, api_create_supplier
from helpers import add_order_action, get_account_id
from tests.helpers import headers
from tests.integration.test_intake_business import create_intake, complete_purchase




@pytest.fixture
def authenticated_mcp_tools(client, db, monkeypatch):
    """Use the same real authenticated host and selected ledger as the HTTP client."""
    from collections import defaultdict
    from instance_identity import get_runtime_identity
    from mcp_server import account_context, tools
    from routers import auth
    from test_support.auth import ensure_test_admin, login_test_mcp_host

    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    ensure_test_admin(db, account_id=get_account_id())
    login_test_mcp_host(client, get_runtime_identity()["instance_id"])
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account(discovered_test_selection(
        tools, {"account_id": get_account_id(), "instance_id": identity["instance_id"]}))
    return tools


def listing(client, **params):
    response = client.get('/api/business-todos', params={'as_of': '2026-10-24', **params}, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def test_facts_execution_and_deferral_follow_actual_business_without_posting(client):
    intake_id = create_intake(client, '待办缺事实.pdf')
    task = next(row for row in listing(client)['items'] if row['key'] == f'intake:{intake_id}')
    assert task['kind'] == 'missing_facts'
    assert task['status'] == 'pending_confirmation'
    assert task['deadline']['status'] == 'unverified'
    assert task['deadline']['overdue'] is None
    before = client.get('/api/finance/journal/moves', headers=headers()).json()
    saved = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0,
        'action': 'defer', 'reason': '虚构资料待供应商补充'}, headers=headers())
    assert saved.status_code == 200, saved.text
    fresh = next(row for row in listing(client)['items'] if row['key'] == task['key'])
    assert fresh['status'] == 'deferred'
    assert fresh['decision']['reason'] == '虚构资料待供应商补充'
    assert fresh['decision']['revision'] == 1
    assert client.get('/api/finance/journal/moves', headers=headers()).json() == before
    other_id, _ = complete_purchase(client, '待办可入账.pdf')
    task = next(row for row in listing(client)['items'] if row['key'] == f'intake:{other_id}')
    assert task['kind'] == 'unposted_advance'
    assert task['title'].endswith('个人垫付未入账')
    assert task['source']['advancer_name'] == '虚构垫付人'
    assert task['status'] == 'pending_execution'
    base = f'/api/intakes/{other_id}/business'
    preview = client.post(base + '/preview', headers=headers()).json()
    done = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
    assert done['status'] == 'executed', done
    assert not any(row['key'] == task['key'] for row in listing(client)['items'])


def test_depreciation_detects_missing_periods_and_clears_after_formal_posting(client):
    asset = client.post('/api/fixed-assets', json={
        "depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用','asset_code': 'FICTIONAL-TODO-ASSET', 'name': '虚构折旧设备',
        'original_value': '1200', 'salvage_rate': '0', 'useful_life': 12, 'start_date': '2026-06-01',
        'payment_method': 'private_advance', 'advancer_name': '虚构垫付人', 'tax_rate': '0'}, headers=headers())
    assert asset.status_code == 200, asset.text
    task = next(row for row in listing(client, as_of='2026-09-30')['items'] if row['kind'] == 'missing_depreciation')
    assert task['source']['periods'] == ['2026-07', '2026-08', '2026-09']
    for period in task['source']['periods']:
        response = client.post(f"/api/fixed-assets/{asset.json()['id']}/depreciate", params={'period': period}, headers=headers())
        assert response.status_code == 200, response.text
        assert response.json()['amount'] == '100.00'
    assert not any(row['kind'] == 'missing_depreciation' for row in listing(client, as_of='2026-09-30')['items'])


def test_history_receipts_and_payment_proof_drive_separate_todos(client):
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    version = create_version(client)
    evidence, _ = upload(client, version)
    review = review_body(version, evidence, values=[{'statement': 'income_statement', 'line_no': 1,
        'column': 'cumulative_amount', 'amount': '123.45', 'unit': '元', 'source': '虚构历史收入栏'}],
        tax_metrics={'accrual_cumulative': '20', 'prepaid_cumulative': '10', 'due_current': '30',
        'paid_current': '0', 'unit': '元', 'source': '虚构所得税原件应补栏'})
    assert client.post('/api/report-versions/evidence/review', json=review, headers=headers()).status_code == 200
    tasks = listing(client)['items']
    assert {'historical_difference', 'missing_receipt', 'pending_payment'} <= {row['kind'] for row in tasks}
    payment = next(row for row in tasks if row['kind'] == 'pending_payment')
    assert payment['source']['remaining_proof'] == '30.00'
    proof, _ = upload(client, version, kind='payment_receipt', filename='虚构缴款.pdf')
    paid = client.post('/api/report-versions/evidence/review', json=review_body(version, proof,
        receipt_no='FICTIONAL-TODO-PAY', occurred_on='2026-10-24', outcome='success', tax_kind='income_tax',
        amount='30', amount_unit='元'), headers=headers())
    assert paid.status_code == 200, paid.text
    assert not any(row['kind'] == 'pending_payment' for row in listing(client)['items'])
    assert any(row['kind'] == 'missing_receipt' for row in listing(client)['items'])
    receipt, _ = upload(client, version, kind='submission_receipt', filename='虚构回执.pdf')
    assert client.post('/api/report-versions/evidence/review', json=review_body(version, receipt,
        receipt_no='FICTIONAL-TODO-RECEIPT', occurred_on='2026-10-23', outcome='success',
        submission_kind='financial_report'), headers=headers()).status_code == 200
    assert not any(row['kind'] == 'missing_receipt' for row in listing(client)['items'])


def test_pending_certification_deferred_state_changes_and_stale_decisions_are_rejected(client):
    intake_id, _ = complete_purchase(client, '虚构未勾选.pdf')
    base = f'/api/intakes/{intake_id}/business'
    preview = client.post(base + '/preview', headers=headers()).json()
    done = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers()).json()
    assert done['status'] == 'executed'
    task = next(row for row in listing(client)['items'] if row['kind'] == 'pending_certification')
    data = {'key': task['key'], 'as_of': '2026-10-24', 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'defer', 'reason': '用户决定稍后核对，非税款核销'}
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 200
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 409
    assert next(row for row in listing(client)['items'] if row['key'] == task['key'])['status'] == 'deferred'
    data.update(expected_revision=1, action='resume', reason='用户决定现在核对')
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 200
    assert next(row for row in listing(client)['items'] if row['key'] == task['key'])['status'] == 'pending_confirmation'


def test_deadlines_require_exact_tax_period_and_historical_identity(client):
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    version = create_version(client)
    evidence, _ = upload(client, version)
    assert client.post('/api/report-versions/evidence/review', headers=headers(), json=review_body(version, evidence,
        tax_metrics={'accrual_cumulative': '0', 'prepaid_cumulative': '0', 'due_current': '30', 'paid_current': None,
                     'unit': '元', 'source': '虚构缴款通知应补栏'})).status_code == 200
    task = next(row for row in listing(client)['items'] if row['kind'] == 'pending_payment')
    assert task['period_start'] == '2026-07-01'
    assert task['period_end'] == '2026-09-30'
    assert task['deadline']['overdue'] is None
    data = {'key': task['key'], 'as_of': '2026-10-24', 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'set_deadline', 'reason': '核对虚构缴款通知', 'deadline': {
        'due_on': '2026-10-26', 'source': '虚构缴款通知第1页；用户明确确认', 'confirmed': True,
        'tax_kind': 'income_tax', 'period_start': '2026-07-01', 'period_end': '2026-09-30',
        'taxpayer_type': task['taxpayer_identity']['type']}}
    # 身份已确认（本 fixture 下是 small_scale）：设截止日应成功，且回读生效。
    # 原写法按运行时身份状态双接受 422/200，身份一旦退化成 unverified，
    # 用例会静默走 422 分支、下面三条断言整段不执行却仍绿。
    assert task['taxpayer_identity']['type'] != 'unverified', (
        "本用例需要已确认身份；unverified 时设截止日必然 422，测不到截止日逻辑")
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 200
    after = next(row for row in listing(client, as_of='2026-10-27')['items'] if row['key'] == task['key'])
    assert after['deadline']['due_on'] == '2026-10-26'
    assert after['deadline']['overdue'] is True
    data['expected_revision'] = 1
    data['deadline']['tax_kind'] = 'vat'
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 422


def test_assistant_shares_todos_and_rejects_account_override(client, authenticated_mcp_tools):
    import pytest
    from errors import BusinessError
    from mcp_server import tools
    create_intake(client, '助手待办.pdf')
    tools = authenticated_mcp_tools
    result = tools.TOOL_HANDLERS['get_business_todos']({'as_of': '2026-10-24'})
    assert result == listing(client)
    task = result['items'][0]
    saved = tools.TOOL_HANDLERS['save_todo_decision']({'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'defer', 'reason': '虚构用户决定暂缓'})
    assert saved["accounting_hint"] == "只保存待办决定，不改变余额或账务状态。"
    assert {key: value for key, value in saved.items() if key != "accounting_hint"} == listing(client)
    with pytest.raises(BusinessError) as failure:
        tools.TOOL_HANDLERS['get_business_todos']({'as_of': '2026-10-24', 'account_id': 9999})
    assert failure.value.code.value == 'TODO_INPUT_INVALID'
    other = client.post('/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构待办隔离公司', 'code': 'FICTIONAL-TODO-OTHER'}, headers=headers()).json()['id']
    other_items = client.get('/api/business-todos', params={'as_of': '2026-10-24'},
                             headers=headers(other)).json()['items']
    own_keys = {item['key'] for item in listing(client)['items']}
    other_keys = {item['key'] for item in other_items}
    # 新账本按 2025-12-01 基线已有确认身份；as_of 晚于基线不应再有补录待办，也不得出现别的账本待办。
    assert other_keys == set()
    assert other_keys.isdisjoint(own_keys)
    attempt = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'defer', 'reason': '不得跨账本'}, headers=headers(other))
    assert attempt.status_code == 404


def test_export_without_receipt_still_requires_receipt(client):
    from tests.integration.test_report_versions import create_version
    from tests.fixtures.report_xls_template import build_template
    from tests.fixtures.report_export_preconditions import save_prior_year_for_export
    version = create_version(client)
    path = f"/api/report-versions/{version['id']}/export"
    template = {'template': ('虚构模板.xls', build_template())}
    # The old unverified opening is a real negative, not a valid export.
    preview_response = client.post(path + '/preview', files=template, headers=headers())
    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()
    assert preview['version_id'] == version['id'] and preview['ready'] is False
    assert any(row['check_code'] == 'opening_balance_check' for row in preview['gate']['blockers'])
    rejected = client.post(path, files=template, data={'expected_fingerprint': preview['fingerprint']}, headers=headers())
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'REPORT_NOT_READY'
    detail_path = path.removesuffix('/export')
    unchanged = client.get(detail_path, headers=headers())
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()['evidence'] == []
    # Save the actual same-book prior-year version using the official API.
    prior = save_prior_year_for_export(client, headers())
    assert prior['account_id'] == version['account_id']
    actual_response = client.post(path + '/preview', files=template, headers=headers())
    assert actual_response.status_code == 200, actual_response.text
    actual = actual_response.json()
    assert actual['version_id'] == version['id'] and actual['ready'] is True
    result = client.post(path, files=template, data={'expected_fingerprint': actual['fingerprint']}, headers=headers())
    assert result.status_code == 200, result.text[:100]
    assert result.headers['x-report-version-id'] == str(version['id'])
    detail = client.get(detail_path, headers=headers())
    assert detail.status_code == 200, detail.text
    assert detail.json()['submission_status'] == 'no_evidence'
    assert any(row['kind'] == 'export_file' for row in detail.json()['evidence'])
    task = next(row for row in listing(client)['items']
                if row['key'] == f"report:{version['id']}:receipt:financial_report")
    assert task['kind'] == 'missing_receipt' and task['source']['state'] == 'no_evidence'


def test_defer_survives_fingerprint_drift_and_keeps_history(client):
    """#74：暂缓是低后果意图，按 task_key 认领——补事实让指纹漂了也不能吞掉用户的暂缓。

    这条用例以前钉的是旧契约（补事实后回落到"待确认"），正是本缺陷被当成
    正常行为写下的断言；口径改成分层认领后同轮升级（AGENTS §1.1）。
    """
    intake_id = create_intake(client, '虚构事实变化.pdf')
    key = f'intake:{intake_id}'
    task = next(row for row in listing(client)['items'] if row['key'] == key)
    saved = client.post('/api/business-todos/decision', json={'key': key, 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0,
        'action': 'defer', 'reason': '等待资料'}, headers=headers())
    assert saved.status_code == 200, saved.text

    patch = client.patch(f'/api/intakes/{intake_id}/business/facts', json={'expected_revision': 0,
        'changes': {'purpose': 'materials', 'description': '供应商回话后再核'}}, headers=headers())
    assert patch.status_code == 200, patch.text

    changed = next(row for row in listing(client)['items'] if row['key'] == key)
    assert changed['fingerprint'] != task['fingerprint']       # 内容确实漂了
    assert changed['status'] == 'deferred'                     # 暂缓仍然生效
    assert changed['decision_history'][0]['reason'] == '等待资料'
    assert changed['decision_stale'] is False   # 暂缓没失效，不该出现失效提示


def test_resume_after_defer_is_not_revived_by_later_drift(client):
    """恢复处理同样是低后果意图：漂了之后仍然生效，不能被更早的暂缓复活。"""
    intake_id = create_intake(client, '虚构恢复后漂移.pdf')
    key = f'intake:{intake_id}'
    task = next(row for row in listing(client)['items'] if row['key'] == key)
    base = {'key': key, 'as_of': '2026-10-24', 'expected_fingerprint': task['fingerprint']}
    assert client.post('/api/business-todos/decision', headers=headers(), json={
        **base, 'expected_revision': 0, 'action': 'defer', 'reason': '先放一放'}).status_code == 200
    assert client.post('/api/business-todos/decision', headers=headers(), json={
        **base, 'expected_revision': 1, 'action': 'resume', 'reason': '现在处理'}).status_code == 200

    assert client.patch(f'/api/intakes/{intake_id}/business/facts', headers=headers(), json={
        'expected_revision': 0, 'changes': {'purpose': 'resale', 'description': '改过用途'}}).status_code == 200

    after = next(row for row in listing(client)['items'] if row['key'] == key)
    assert after['status'] == after['base_status'] != 'deferred'


def test_confirmed_deadline_goes_stale_when_content_drifts(client):
    """高后果决定（确认缴款期限）不能被一起放宽：内容变了就失效，并且要看得见。"""
    intake_id = create_intake(client, '虚构期限漂移.pdf')
    key = f'intake:{intake_id}'
    assert client.patch(f'/api/intakes/{intake_id}/business/facts', headers=headers(), json={
        'expected_revision': 0, 'changes': {
            'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
            'delivery_completed': True}}).status_code == 200
    task = next(row for row in listing(client)['items'] if row['key'] == key)
    assert task['period_end'] == '2026-09-28'
    assert task['deadline']['status'] == 'unverified'

    saved = client.post('/api/business-todos/decision', headers=headers(), json={
        'key': key, 'as_of': '2026-10-24', 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'set_deadline', 'reason': '按通知核对期限',
        'deadline': {'due_on': '2026-10-26', 'source': '虚构缴款通知第1页；用户明确确认',
                     'confirmed': True, 'tax_kind': task['tax_kind'],
                     'period_start': task['period_start'], 'period_end': task['period_end'],
                     'taxpayer_type': task['taxpayer_identity']['type']}})
    assert saved.status_code == 200, saved.text
    confirmed = next(row for row in listing(client)['items'] if row['key'] == key)
    assert confirmed['deadline']['status'] == 'confirmed'
    assert confirmed['deadline']['due_on'] == '2026-10-26'
    assert confirmed['decision_stale'] is False

    assert client.patch(f'/api/intakes/{intake_id}/business/facts', headers=headers(), json={
        'expected_revision': 1, 'changes': {'description': '补一句说明，票面金额未变'}}).status_code == 200

    after = next(row for row in listing(client)['items'] if row['key'] == key)
    assert after['fingerprint'] != confirmed['fingerprint']
    assert after['deadline']['status'] == 'unverified'      # 期限不再冒充已确认
    assert after['decision_stale'] is True                  # 且必须可见


def test_historical_identity_is_resolved_by_period_not_current_type(client, authenticated_mcp_tools):
    from mcp_server import tools
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    tools = authenticated_mcp_tools
    assert tools.TOOL_HANDLERS['switch_taxpayer_type']({'taxpayer_type': 'small_scale', 'effective_date': '2026-01-01', 'basis': '合成主管机关身份通知'})['ok']
    assert tools.TOOL_HANDLERS['switch_taxpayer_type']({'taxpayer_type': 'general', 'effective_date': '2026-10-01', 'basis': '合成主管机关身份通知'})['ok']
    version = create_version(client)
    evidence, _ = upload(client, version)
    reviewed = client.post('/api/report-versions/evidence/review', headers=headers(), json=review_body(version, evidence,
        tax_metrics={'due_current': '30', 'unit': '元', 'source': '虚构第三季度缴款通知'}))
    assert reviewed.status_code == 200, reviewed.text
    task = next(row for row in listing(client)['items'] if row['kind'] == 'pending_payment')
    assert task['taxpayer_identity']['type'] == 'small_scale'
    data = {'key': task['key'], 'as_of': '2026-10-24', 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'set_deadline', 'reason': '用户核对原件', 'deadline': {
        'due_on': '2026-10-26', 'source': '虚构第三季度缴款通知第1页', 'confirmed': True,
        'tax_kind': 'income_tax', 'period_start': '2026-07-01', 'period_end': '2026-09-30', 'taxpayer_type': 'small_scale'}}
    assert client.post('/api/business-todos/decision', json=data, headers=headers()).status_code == 200
    task = next(row for row in listing(client, as_of='2026-10-27')['items'] if row['kind'] == 'pending_payment')
    assert task['deadline']['overdue'] is True
    assert task['deadline']['source'] == '虚构第三季度缴款通知第1页'


def test_unmatched_bank_statement_is_specific_unreconciled_todo(client):
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'FICTIONAL-TODO-BANK'}, headers=headers())
    assert bank.status_code == 200, bank.text
    statement = client.post('/api/bank/statement', json={'bank_account_id': bank.json()['id'],
        'period_start': '2026-09-01', 'period_end': '2026-09-30',
        'opening_balance': 0, 'closing_balance': 4.34,
        'basis_source_type': 'system_query', 'basis_source_detail': '虚构对账单原文数字',
        'basis_confirmed': True,
        'lines': [{'transaction_date': '2026-09-21', 'amount': 4.34, 'description': '虚构未核销利息'}]}, headers=headers())
    assert statement.status_code == 200, statement.text
    task = next(row for row in listing(client)['items'] if row['kind'] == 'unreconciled')
    assert task['source']['amount'] == '4.34'
    assert task['source']['bank_account_id'] == bank.json()['id']
    assert task['source']['statement_id'] == statement.json()['id']
    assert task['route'] == (f"/bank-reconcile?period=2026-09&bank_account_id={bank.json()['id']}"
                             f"&statement_id={statement.json()['id']}&line={task['source']['line_id']}")


def test_two_decisions_cannot_silently_overwrite_each_other(client):
    """同一 revision 的第二次决定必须 409，不能静默覆盖第一次。

    原写法用 ThreadPoolExecutor 共享同一个 TestClient 与同一个 DB Session：
    客户端非线程安全，两请求若被串行化则恒得 [200,409]，测不到真并发；
    SQLite 锁冲突时还可能冒 500。结果不确定，属假并发。
    改为顺序重放同一 revision——这才是「不能静默覆盖」的可判据形态。
    """
    create_intake(client, '虚构并发待办.pdf')
    task = listing(client)['items'][0]
    data = {'key': task['key'], 'as_of': '2026-10-24',
            'expected_fingerprint': task['fingerprint'],
            'expected_revision': 0, 'action': 'defer', 'reason': '明确暂缓'}

    first = client.post('/api/business-todos/decision', json=data, headers=headers())
    assert first.status_code == 200, first.text

    # 同一 expected_revision 再提交一次（revision 已变成 1）→ 必须冲突
    second = client.post('/api/business-todos/decision', json=data, headers=headers())
    assert second.status_code == 409, second.text

    # 第一次的决定必须还在，没被第二次覆盖
    after = next(row for row in listing(client)['items'] if row['key'] == task['key'])
    assert after['status'] == 'deferred'


def test_database_failure_returns_explicit_failure_not_empty_todos(client):
    from main import app
    from database import get_db
    previous = app.dependency_overrides[get_db]
    class UnavailableDatabase:
        def query(self, *args):
            raise ConnectionError('虚构数据库不可用')
    app.dependency_overrides[get_db] = lambda: UnavailableDatabase()
    try:
        response = client.get('/api/business-todos?as_of=2026-10-24', headers=headers())
        assert response.status_code == 503, response.text
        error = response.json()['error']
        assert error['code'] == 'TODO_QUERY_FAILED'
        assert error['action'] == 'retry'
        assert {'code', 'message', 'action', 'action_data', 'data', 'ai_instruction'} == set(error)
    finally:
        app.dependency_overrides[get_db] = previous


def test_asset_and_tax_metric_differences_also_generate_history_todos(client):
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    version = create_version(client)
    evidence, _ = upload(client, version)
    response = client.post('/api/report-versions/evidence/review', json=review_body(version, evidence,
        asset_quarters=[{'quarter': 1, 'opening_amount': '10', 'closing_amount': '20', 'unit': '元', 'source': '虚构季度资产栏'}],
        tax_metrics={'accrual_cumulative': '21', 'unit': '元', 'source': '虚构所得税计提栏'}), headers=headers())
    assert response.status_code == 200, response.text
    task = next(row for row in listing(client)['items'] if row['kind'] == 'historical_difference')
    assert task['source']['taxes'][0]['external_amount'] == '21.00'
    assert task['source']['missing_quarters'] == [2, 3]


def test_quarter_asset_todo_disappears_when_current_books_match_external(client):
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'FICTIONAL-METRIC-FIX'}, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={"cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'bank_balance': '100', 'paid_in_capital': '100'}, headers=headers()).status_code == 200
    version = create_version(client)
    evidence, _ = upload(client, version)
    reviewed = client.post('/api/report-versions/evidence/review', headers=headers(), json=review_body(version, evidence,
        asset_quarters=[{'quarter': q, 'opening_amount': '100' if q == 1 else '120', 'closing_amount': '120',
                         'unit': '元', 'source': '虚构完整季度原件'} for q in (1, 2, 3)]))
    assert reviewed.status_code == 200, reviewed.text
    assert any(row['key'].endswith('metrics:1') for row in listing(client)['items'])
    assert client.post('/api/bank/entry', json={'entry_type': 'interest_income', 'amount': '20',
        'transaction_date': '2026-03-21', 'bank_account_id': bank.json()['id']}, headers=headers()).status_code == 200
    assert not any(row['key'].endswith('metrics:1') for row in listing(client)['items'])
    # 旧版本仍过期；消除已补正差异不应覆盖旧报送。
    assert any(row['key'].endswith(':stale') for row in listing(client)['items'])


def test_certification_period_is_unknown_until_explicit_evidence_confirmed(client, authenticated_mcp_tools):
    from mcp_server import tools
    tools = authenticated_mcp_tools
    tools.TOOL_HANDLERS['switch_taxpayer_type']({'taxpayer_type': 'small_scale', 'effective_date': '2026-01-01', 'basis': '合成主管机关身份通知'})
    tools.TOOL_HANDLERS['switch_taxpayer_type']({'taxpayer_type': 'general', 'effective_date': '2026-10-01', 'basis': '合成主管机关身份通知'})
    product_id, _ = api_create_product(client, headers())
    supplier_id, _ = api_create_supplier(client, headers(), name='虚构供应商')
    invoice = client.post('/api/invoices', json=add_order_action({
        "certification_status": 'pending', "is_red_invoice": False,
        'invoice_no': 'FICTIONAL-JULY-OCT', 'direction': 'in',
        'invoice_type': 'special', 'counterparty_name': '虚构供应商', 'issue_date': '2026-07-10',
        'tax_rate': '0.13', 'amount_with_tax': '113', 'amount_without_tax': '100', 'tax_amount': '13',
        'business_date': '2026-07-10', 'partner_id': supplier_id,
        'payment_method': 'company', 'purpose': 'resale'}, product_id=product_id), headers=headers())
    assert invoice.status_code == 200, invoice.text
    task = next(row for row in listing(client)['items'] if row['kind'] == 'pending_certification')
    assert task['period_start'] is None
    assert task['taxpayer_identity']['type'] == 'unverified'
    decision = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'set_deadline',
        'reason': '用户确认原件所列10月办理属期', 'deadline': {'due_on': '2026-11-18',
        'source': '虚构平台10月用途确认通知第1页', 'confirmed': True, 'tax_kind': 'vat',
        'period_start': '2026-10-01', 'period_end': '2026-10-31', 'taxpayer_type': 'general'}}, headers=headers())
    assert decision.status_code == 200, decision.text
    after = next(row for row in listing(client)['items'] if row['key'] == task['key'])
    assert after['period_start'] == '2026-10-01'
    assert after['taxpayer_identity']['type'] == 'general'
    assert after['deadline']['due_on'] == '2026-11-18'
    corrected = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 1, 'action': 'set_deadline',
        'reason': '按新原件更正到11月属期', 'deadline': {'due_on': '2026-12-18',
        'source': '虚构平台11月用途确认更正通知', 'confirmed': True, 'tax_kind': 'vat',
        'period_start': '2026-11-01', 'period_end': '2026-11-30', 'taxpayer_type': 'general'}}, headers=headers())
    assert corrected.status_code == 200, corrected.text
    after = next(row for row in listing(client)['items'] if row['key'] == task['key'])
    assert after['period_start'] == '2026-11-01'
    assert len(after['decision_history']) == 2


def _expected_sort_key(row):
    """任务书排序语义的测试侧编码：组0超期→组1有期限→组2执行失败→组3其余；
    组内无期限排末尾，再按 (due_on, period_end, key) 升序。"""
    deadline = row['deadline']
    return (0 if deadline['overdue'] is True else (1 if deadline['due_on'] else
            (2 if row['status'] == 'execution_failed' else 3)),
            0 if deadline['due_on'] else 1, deadline['due_on'] or '',
            row['period_end'] or '', row['key'])


def _position(items, row):
    return [index for index, item in enumerate(items) if item['key'] == row['key']][0]


def _make_pending_payment_with_deadline(client, filename, due_on='2026-10-26'):
    """先例同 test_deadlines_require_exact_tax_period_and_historical_identity：
    报表版本 + 历史原件审核出 pending_payment，再设已确认期限。"""
    from tests.integration.test_report_versions import create_version
    from tests.integration.test_report_evidence import upload, review_body
    version = create_version(client)
    evidence, _ = upload(client, version)
    assert client.post('/api/report-versions/evidence/review', headers=headers(), json=review_body(version, evidence,
        tax_metrics={'accrual_cumulative': '0', 'prepaid_cumulative': '0', 'due_current': '30', 'paid_current': None,
                     'unit': '元', 'source': '虚构缴款通知应补栏'})).status_code == 200
    task = next(row for row in listing(client)['items'] if row['kind'] == 'pending_payment')
    # 身份已确认才设得了期限；unverified 时必 422，测不到期限逻辑。
    assert task['taxpayer_identity']['type'] != 'unverified', (
        "本用例需要已确认身份；unverified 时设截止日必然 422，测不到截止日逻辑")
    saved = client.post('/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'set_deadline',
        'reason': '核对虚构缴款通知', 'deadline': {'due_on': due_on, 'source': '虚构缴款通知第1页；用户明确确认',
        'confirmed': True, 'tax_kind': 'income_tax', 'period_start': task['period_start'],
        'period_end': task['period_end'], 'taxpayer_type': task['taxpayer_identity']['type']}},
        headers=headers())
    assert saved.status_code == 200, saved.text
    return task


def test_todo_listing_is_deterministic_across_calls(client):
    """①同一份数据两次调用 items 完全一致，且整表按排序键非降（键尾带 key 兜底）。

    造数跨组（组0超期 + 组3无期限），让非降断言真正分辨排序行为，
    不给"拼接顺序恰好等于排序序"的数据盲区留过路。
    """
    create_intake(client, '排序稳定性.pdf')
    complete_purchase(client, '排序垫付待入账.pdf')
    _make_pending_payment_with_deadline(client, '排序超期缴款.pdf')
    items = listing(client, as_of='2026-10-27')['items']
    assert len(items) >= 3
    assert listing(client, as_of='2026-10-27')['items'] == items
    keys = [_expected_sort_key(row) for row in items]
    assert keys == sorted(keys)


def test_overdue_todo_lists_first(client):
    """②已超期任务排最前（组0），无期限对照任务排其后。"""
    control_id = create_intake(client, '排序超期对照.pdf')
    task = _make_pending_payment_with_deadline(client, '排序超期缴款.pdf')
    items = listing(client, as_of='2026-10-27')['items']
    overdue = next(row for row in items if row['key'] == task['key'])
    assert overdue['deadline']['due_on'] == '2026-10-26'
    assert overdue['deadline']['overdue'] is True
    control = next(row for row in items if row['key'] == f'intake:{control_id}')
    assert control['deadline']['overdue'] is not True
    assert items[0]['key'] == task['key']
    assert _position(items, overdue) < _position(items, control)


def test_todo_with_deadline_lists_before_todo_without(client):
    """③有已确认期限（未超期）的任务排在无期限任务之前（组1 < 组3）。"""
    plain_id = create_intake(client, '排序无期限.pdf')
    task = _make_pending_payment_with_deadline(client, '排序有期限缴款.pdf')
    items = listing(client)['items']
    due = next(row for row in items if row['key'] == task['key'])
    assert due['deadline']['due_on'] == '2026-10-26'
    assert due['deadline']['overdue'] is False
    plain = next(row for row in items if row['key'] == f'intake:{plain_id}')
    assert plain['deadline']['due_on'] is None
    assert _position(items, due) < _position(items, plain)


def test_execution_failed_todo_lists_before_plain_todo(client):
    """④执行失败任务排在普通任务之前（组2 < 组3）。先例：不完整采购事实预演失败。"""
    plain_id = create_intake(client, '排序普通待办.pdf')
    failed_id = create_intake(client, '排序执行失败.pdf')
    assert client.patch(f'/api/intakes/{failed_id}/business/facts', headers=headers(),
        json={'expected_revision': 0, 'changes': {'business_kind': 'purchase'}}).status_code == 200
    preview = client.post(f'/api/intakes/{failed_id}/business/preview', headers=headers()).json()
    assert preview['status'] == 'failed', preview
    items = listing(client)['items']
    failed = next(row for row in items if row['key'] == f'intake:{failed_id}')
    plain = next(row for row in items if row['key'] == f'intake:{plain_id}')
    assert failed['status'] == 'execution_failed'
    assert plain['status'] == 'pending_confirmation'
    assert plain['deadline']['due_on'] is None
    assert _position(items, failed) < _position(items, plain)


def test_validate_route_rejects_dead_path_and_unregistered_param():
    """生成期护栏直测：死链路径与未登记参数键都抛 ValueError（正例成对验证放行）。"""
    from services.business_todos import _validate_route
    with pytest.raises(ValueError):
        _validate_route('/sales')
    with pytest.raises(ValueError):
        _validate_route('/purchases')
    with pytest.raises(ValueError):
        _validate_route('/intake?secret=1')
    assert _validate_route('/intake?intake=3') == '/intake?intake=3'
    assert _validate_route('/') == '/'


def test_invoice_discrepancy_todo_routes_to_real_purchase_page(client):
    """后补发票差额待办的 route 落到真实采购记录页并带采购单定位（原 /purchases 是死链）。"""
    hs = headers()
    supplier_id, supplier = api_create_supplier(client, hs)
    product_id, _ = api_create_product(client, hs)
    supplier_name = supplier['data']['name'] if 'data' in supplier else supplier['name']
    purchase = client.post('/api/purchases/no-invoice', json={
        'supplier_id': supplier_id, 'business_date': '2026-06-01', 'payment_method': 'company',
        'payment_status': 'unpaid', 'purpose': 'resale',
        'items': [{'product_id': product_id, 'quantity': 10, 'unit_price': '100.00'}],
        'idempotency_key': f'no-invoice-{uuid.uuid4().hex[:12]}'}, headers=hs)
    assert purchase.status_code == 200, purchase.text
    order_id = purchase.json()['data']['purchase_id']
    invoice = client.post('/api/invoices/quick', json={
        'certification_status': 'n_a', 'is_red_invoice': False,
        'invoice_no': f'INV-DISC-{uuid.uuid4().hex[:8]}', 'direction': 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': '1212.00', 'tax_amount': '0.00', 'tax_rate': '0.00',
        'counterparty_name': supplier_name, 'seller_name': supplier_name, 'buyer_name': '本账本',
        'issue_date': '2026-06-01', 'purchase_order_action': 'link_existing', 'related_order_id': order_id,
        'items': [{'product_id': product_id, 'quantity': 10, 'unit_price': '121.20', 'tax_rate': '0.00'}]},
        headers=hs)
    assert invoice.status_code == 200, invoice.text
    task = next(row for row in listing(client, as_of=date.today().isoformat())['items']
                if row['key'].startswith('invoice_discrepancy:')
                and row['source']['purchase_order_id'] == order_id)
    assert task['route'].startswith('/supply-chain?tab=purchases&order=')
    assert task['route'] == f'/supply-chain?tab=purchases&order={order_id}'


def test_suspended_order_todos_route_to_real_pages(client, db, fresh_tables):
    """A future order is suspended, not a posted invoice; its todo must lead to a real page."""
    from tests.integration.test_no_invoice_persistent_attempts import _setup
    future = (date.today() + timedelta(days=40)).isoformat()
    _, sale_headers, sale_body = _setup(client, db, "sales")
    sale = client.post("/api/sales/no-invoice", headers=sale_headers,
                       json={**sale_body, "business_date": future, "idempotency_key": "future-todo-sale"})
    assert sale.status_code == 200, sale.text
    sale_order_id = sale.json()["entity_id"]
    _, purchase_headers, purchase_body = _setup(client, db, "purchases")
    purchase = client.post("/api/purchases/no-invoice", headers=purchase_headers,
                           json={**purchase_body, "business_date": future, "idempotency_key": "future-todo-purchase"})
    assert purchase.status_code == 200, purchase.text
    purchase_order_id = purchase.json()["entity_id"]
    items = listing(client)["items"]
    sale_task = next(row for row in items if row["key"] == f"suspended:sale_order:{sale_order_id}")
    assert sale_task["route"] == "/sales-customers"
    purchase_task = next(row for row in items
                         if row["key"] == f"suspended:purchase_order:{purchase_order_id}")
    assert purchase_task["route"] == f"/supply-chain?tab=purchases&order={purchase_order_id}"
    assert sale_task["source"]["business_date"] == future and sale_task["source"]["due"] is False
    assert purchase_task["source"]["business_date"] == future and purchase_task["source"]["due"] is False
