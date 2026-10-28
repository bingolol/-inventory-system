"""从公开业务入口验证报表快照与当前账本的差异，不调整真实数据。"""
from helpers import make_headers, get_account_id
import pytest


def headers(account_id=None):
    return make_headers(operator='user', account_id=account_id or get_account_id())


def create_version(client):
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    result = client.post('/api/report-versions', json={'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '以已确认业务为本次口径，历史差异单列', 'expected_fingerprint': report['prepared_fingerprint']}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json()


def test_saved_report_is_immutable_and_change_marks_old_version_stale_with_amounts(client):
    before = client.get('/api/finance/journal/moves', headers=headers()).json()['total']
    original = create_version(client)
    assert client.get('/api/finance/journal/moves', headers=headers()).json()['total'] == before
    logs = client.get('/api/logs', params={'entity_type': 'report_version'}, headers=headers()).json()['items']
    assert len(logs) == 1
    assert logs[0]['entity_id'] == original['id']
    assert original['stale'] is False
    assert original['basis_note'] == '以已确认业务为本次口径，历史差异单列'
    snapshot = original['snapshot']
    change = client.post('/api/expenses', json={'category': '房租', 'amount': '123.45',
        'expense_date': '2026-07-10', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert change.status_code == 200, change.text
    response = client.get(f"/api/report-versions/{original['id']}", headers=headers())
    assert response.status_code == 200, response.text
    current = response.json()
    assert current['snapshot'] == snapshot
    assert current['stale'] is True
    delta = next(row for row in current['differences'] if row['statement'] == 'income_statement'
        and row['line_no'] == 14 and row['column'] == 'period_amount')
    assert delta['saved_amount'] == '0.00'
    assert delta['current_amount'] == '123.45'
    assert delta['difference'] == '123.45'
    second = create_version(client)
    assert second['id'] != original['id']
    assert second['stale'] is False
    assert client.get(f"/api/report-versions/{original['id']}", headers=headers()).json()['snapshot'] == snapshot


def test_other_account_cannot_read_saved_version_or_its_differences(client):
    version = create_version(client)
    other = client.post('/api/accounts', json={'name': '虚构版本隔离公司', 'code': 'REPORT-VERSION-OTHER'}, headers=headers())
    assert other.status_code == 200, other.text
    result = client.get(f"/api/report-versions/{version['id']}", headers=headers(other.json()['id']))
    assert result.status_code == 404, result.text
    listing = client.get('/api/report-versions', headers=headers(other.json()['id']))
    assert listing.status_code == 200, listing.text
    assert listing.json()['items'] == []


def test_assistant_saves_and_reads_the_same_persistent_version(client):
    from mcp_server import tools
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
    report = tools.TOOL_HANDLERS['get_financial_report']({'report_type': 'quarterly', 'date': '2026-09-30'})
    saved = tools.TOOL_HANDLERS['save_report_version']({'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '虚构业务口径，经用户明确确认', 'expected_fingerprint': report['prepared_fingerprint']})
    result = tools.TOOL_HANDLERS['get_report_version']({'version_id': saved['id']})
    response = client.get(f"/api/report-versions/{saved['id']}", headers=headers())
    assert response.status_code == 200, response.text
    assert result == response.json()
    assert result['external_status'] == 'no_evidence'
    logs = client.get('/api/logs', params={'entity_type': 'report_version'}, headers=headers()).json()['items']
    assert len(logs) == 1
    assert logs[0]['operator'] == 'ai'


@pytest.mark.parametrize('extra', [{'account_id': 99999}, {'operator': 'user'}, {'basis_note': ' '}])
def test_assistant_cannot_override_context_or_guess_missing_basis(client, extra):
    from errors import BusinessError
    from mcp_server import tools
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
    report = tools.TOOL_HANDLERS['get_financial_report']({'report_type': 'quarterly', 'date': '2026-09-30'})
    with pytest.raises(BusinessError) as error:
        tools.TOOL_HANDLERS['save_report_version']({'report_type': 'quarterly', 'date': '2026-09-30',
            'basis_note': '明确核算口径', 'expected_fingerprint': report['prepared_fingerprint'], **extra})
    assert error.value.code.value == 'REPORT_VERSION_INPUT_INVALID'
    assert client.get('/api/report-versions', headers=headers()).json()['items'] == []


def test_save_rejects_a_report_changed_since_user_viewed_it(client):
    original = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    change = client.post('/api/expenses', json={'category': '房租', 'amount': '123.45',
        'expense_date': '2026-07-10', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert change.status_code == 200, change.text
    result = client.post('/api/report-versions', json={'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '使用刚才查看的口径', 'expected_fingerprint': original.get('prepared_fingerprint', '0' * 64)}, headers=headers())
    assert result.status_code == 409, result.text
    assert result.json()['error']['code'] == 'REPORT_VERSION_STALE'
    assert client.get('/api/report-versions', headers=headers()).json()['items'] == []


def test_anchor_trace_comparison_recalculates_prior_period(client):
    trace = client.get('/api/report-trace', params={
        'anchor_key': 'monthly:2026-09-01:2026-09-30',
        'statement': 'income_statement', 'line': 'IS-1',
    }, headers=headers()).json()
    comparison = trace['comparison']
    assert comparison['available'] is True
    assert comparison['basis'] == 'prior_period'
    assert comparison['prior_period'] == '2026-08-01~2026-08-31'
    assert comparison['prior_source'] == 'recalculated'
    assert comparison['prior_source_label'] == '实时重算'
    assert comparison['readonly'] is True


def test_trace_comparison_uses_saved_prior_period_version(client):
    august = client.get('/api/financial-reports/cwbb-xqykjzz', params={
        'report_type': 'monthly', 'date': '2026-08-31'}, headers=headers()).json()
    saved = client.post('/api/report-versions', json={
        'report_type': 'monthly', 'date': '2026-08-31',
        'basis_note': 'T5 上期保存版本',
        'expected_fingerprint': august['prepared_fingerprint'],
    }, headers=headers())
    assert saved.status_code == 200, saved.text
    saved_version = saved.json()
    trace = client.get('/api/report-trace', params={
        'anchor_key': 'monthly:2026-09-01:2026-09-30',
        'statement': 'income_statement', 'line': 'IS-1',
    }, headers=headers()).json()
    comparison = trace['comparison']
    assert comparison['prior_period'] == '2026-08-01~2026-08-31'
    assert comparison['prior_source'] == 'saved_version'
    assert comparison['prior_source_label'] == '保存版本'
    assert comparison['prior_version_id'] == saved_version['id']


def test_version_trace_exposes_history_three_columns_without_changing_amounts(client):
    from tests.integration.test_report_evidence import review_body, upload
    version = create_version(client)
    evidence, _ = upload(client, version)
    reviewed = client.post('/api/report-versions/evidence/review', json=review_body(
        version, evidence, values=[{
            'statement': 'balance_sheet', 'line_no': 51, 'column': 'end_amount',
            'amount': '92.87', 'unit': '元', 'source': '旧报表第51行未分配利润',
        }]), headers=headers())
    assert reviewed.status_code == 200, reviewed.text

    trace = client.get(f"/api/report-versions/{version['id']}/trace", params={
        'statement': 'balance_sheet', 'line': 51}, headers=headers()).json()
    comparison = trace['comparison']
    assert comparison['basis'] == 'year_start'
    assert comparison['prior_source'] == 'report_snapshot'
    historical = comparison['historical'][0]
    saved_row = next(row for row in version['snapshot']['balance_sheet']
                     if row['line_no'] == 51)
    assert historical['external_amount'] == '92.87'
    assert historical['saved_amount'] == format(saved_row['end_amount'], '.2f')
    assert historical['current_amount'] == historical['saved_amount']
    assert trace['amount'] == historical['saved_amount']
    assert '历史衔接差异' in comparison['historical_note']
    assert '不进入本期利润' in comparison['historical_note']

    profit_trace = client.get(f"/api/report-versions/{version['id']}/trace", params={
        'statement': 'income_statement', 'line': 32}, headers=headers()).json()
    profit_row = next(row for row in version['snapshot']['income_statement']
                      if row['line_no'] == 32)
    assert profit_trace['amount'] == format(profit_row['period_amount'], '.2f')
