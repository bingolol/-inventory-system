"""从公开业务入口验证报表快照与当前账本的差异，不调整真实数据。"""
import asyncio
import json

import database
from test_support.auth import ensure_test_user, issue_test_token
from helpers import get_account_id
from tests.factories import create_version, headers
import pytest


@pytest.fixture
def selected_mcp(client, db, monkeypatch):
    """显式真实成员令牌和当前可见的永久代际，仅给实际助手业务用例。"""
    from mcp_server import account_context, tools

    # 授权网页读取也使用真实合成管理员令牌，先完成签发再比较持久状态。
    books = client.get('/api/accounts', headers=headers())
    assert books.status_code == 200, books.text
    account_id = get_account_id()
    user = ensure_test_user(db, account_id=account_id, username="report-version-member", role="user")
    assert user.account_id == account_id and user.role == "user"
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", issue_test_token(db, user))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert context["current_account"] is None
    book, = context["accounts"]
    assert book["id"] == account_id and len(book["ledger_uid"]) == 32
    selected = tools.set_current_account({
        "account_id": account_id, "instance_id": context["identity"]["instance_id"],
        "ledger_uid": book["ledger_uid"],
    })
    assert selected["ok"] and selected["current_account"] == book
    return book


def _snapshot(db):
    db.expire_all()
    return tuple(
        (table.name, tuple(tuple(row) for row in db.execute(
            table.select().order_by(*table.primary_key.columns))))
        for table in database.Base.metadata.sorted_tables
    )


def _sdk(name, arguments):
    from mcp_server import server
    result = asyncio.run(server.call_tool(name, dict(arguments)))
    blocks = result if isinstance(result, list) else result.content
    return bool(getattr(result, "isError", False)), json.loads(blocks[0].text)


def test_saved_report_is_immutable_and_change_marks_old_version_stale_with_amounts(client, db):
    before = client.get('/api/finance/journal/moves', headers=headers()).json()['total']
    original = create_version(client)
    assert client.get('/api/finance/journal/moves', headers=headers()).json()['total'] == before
    logs = client.get('/api/logs', params={'entity_type': 'report_version'}, headers=headers()).json()['items']
    assert len(logs) == 1
    assert logs[0]['entity_id'] == original['id']
    assert original['stale'] is False
    assert original['account_id'] == get_account_id()
    assert original['basis_note'] == '以已确认业务为本次口径，历史差异单列'
    snapshot = original['snapshot']
    change = client.post('/api/expenses', json={
        "functional_category": '管理费用','category': '房租', 'amount': '123.45',
        'expense_date': '2026-07-10', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert change.status_code == 200, change.text
    response = client.get(f"/api/report-versions/{original['id']}", headers=headers())
    assert response.status_code == 200, response.text
    current = response.json()
    assert current['snapshot'] == snapshot
    assert current['id'] == original['id'] and current['account_id'] == get_account_id()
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

    # The selector consumes only these four fields from the actual list, not
    # all nested details. Readback uses the persisted original and new version.
    db.rollback()
    before_list = _snapshot(db)
    db.rollback()
    listing = client.get('/api/report-versions', headers=headers())
    assert listing.status_code == 200, listing.text
    items = listing.json()['items']
    assert [row['id'] for row in items] == [second['id'], original['id']]
    assert all(type(row['id']) is int and row['id'] > 0 for row in items)
    assert all(type(row['stale']) is bool for row in items)
    assert [(row['period_start'], row['period_end'], row['stale']) for row in items] == [
        ('2026-07-01', '2026-09-30', False), ('2026-07-01', '2026-09-30', True)]
    db.rollback()
    assert _snapshot(db) == before_list


def test_other_account_cannot_read_saved_version_or_its_differences(client):
    version = create_version(client)
    other = client.post('/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构版本隔离公司', 'code': 'REPORT-VERSION-OTHER'}, headers=headers())
    assert other.status_code == 200, other.text
    result = client.get(f"/api/report-versions/{version['id']}", headers=headers(other.json()['id']))
    assert result.status_code == 404, result.text
    listing = client.get('/api/report-versions', headers=headers(other.json()['id']))
    assert listing.status_code == 200, listing.text
    assert listing.json()['items'] == []


def test_assistant_saves_and_reads_the_same_persistent_version(client, db, selected_mcp, monkeypatch):
    from mcp_server import account_context, tools

    selection = {'report_type': 'quarterly', 'date': '2026-09-30'}
    before = _snapshot(db)
    rejected, report = _sdk('get_financial_report', selection)
    assert not rejected and len(report['prepared_fingerprint']) == 64
    assert _snapshot(db) == before
    request = {
        **selection, 'basis_note': '虚构业务口径，经用户明确确认',
        'expected_fingerprint': report['prepared_fingerprint'],
    }
    # 匿名/未选账拒绝真实SDK读、保存和预演，不能产生版本或会计凭证。
    operations = (
        ('get_financial_report', selection),
        ('save_report_version', request),
        ('save_report_version', {**request, 'dry_run': True}),
    )
    with monkeypatch.context() as anonymous:
        anonymous.delenv("INVENTORY_MCP_ACCESS_TOKEN")
        for name, args in operations:
            denied, result = _sdk(name, args)
            assert denied and result['error']['code'] == 'AUTH_REQUIRED'
            assert 'confirm_token' not in result
            assert _snapshot(db) == before
    with monkeypatch.context() as unselected:
        unselected.setattr(account_context, "_current_account_id", 0)
        unselected.setattr(account_context, "_current_ledger_uid", None)
        unselected.setattr(account_context, "_current_lifecycle_revision", None)
        for name, args in operations:
            denied, result = _sdk(name, args)
            assert denied and result['error']['code'] == 'ACCOUNT_SELECTION_REQUIRED'
            assert 'confirm_token' not in result
            assert _snapshot(db) == before

    assert tools.get_connection_context({})["current_account"] == selected_mcp
    rejected, preview = _sdk('save_report_version', {**request, 'dry_run': True})
    assert not rejected and preview['dry_run']
    assert _snapshot(db) == before
    rejected, saved = _sdk('save_report_version', request)
    assert not rejected and saved['account_id'] == selected_mcp['id']
    after_save = _snapshot(db)

    # Same actual persistent version from public MCP and HTTP, not a second save.
    rejected, result = _sdk('get_report_version', {'version_id': saved['id']})
    assert not rejected
    response = client.get(f"/api/report-versions/{saved['id']}", headers=headers())
    assert response.status_code == 200, response.text
    assert result == response.json()
    assert result['external_status'] == 'no_evidence'
    logs = client.get('/api/logs', params={'entity_type': 'report_version'}, headers=headers()).json()['items']
    assert len(logs) == 1
    assert logs[0]['operator'] == 'ai' and logs[0]['entity_id'] == saved['id']
    assert _snapshot(db) == after_save


@pytest.mark.parametrize('extra', [{'account_id': 99999}, {'operator': 'user'}, {'basis_note': ' '}])
def test_assistant_cannot_override_context_or_guess_missing_basis(client, db, selected_mcp, extra):
    from errors import BusinessError
    from mcp_server import tools

    before = _snapshot(db)
    report = tools.TOOL_HANDLERS['get_financial_report']({'report_type': 'quarterly', 'date': '2026-09-30'})
    request = {'report_type': 'quarterly', 'date': '2026-09-30',
               'basis_note': '明确核算口径', 'expected_fingerprint': report['prepared_fingerprint'], **extra}
    # Preserve the domain adapter's exact invalid-input contract; the actual SDK also
    # rejects unknown protocol parameters earlier, before any reporting command.
    with pytest.raises(BusinessError) as error:
        tools.TOOL_HANDLERS['save_report_version'](request)
    assert error.value.code.value == 'REPORT_VERSION_INPUT_INVALID'
    assert _snapshot(db) == before
    sdk_error = 'REPORT_VERSION_INPUT_INVALID' if 'basis_note' in extra else 'VALIDATION_ERROR'
    for dry_run in (True, False):
        rejected, result = _sdk('save_report_version', {**request, 'dry_run': dry_run})
        assert rejected and result['error']['code'] == sdk_error
        assert 'confirm_token' not in result
        assert _snapshot(db) == before
    assert client.get('/api/report-versions', headers=headers()).json()['items'] == []
    assert tools.get_connection_context({})['current_account'] == selected_mcp
    assert _snapshot(db) == before


def test_save_rejects_a_report_changed_since_user_viewed_it(client):
    original = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    change = client.post('/api/expenses', json={
        "functional_category": '管理费用','category': '房租', 'amount': '123.45',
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


def test_trace_read_targets_both_routes_are_scoped_and_read_only(client, db):
    version = create_version(client)
    other = client.post('/api/accounts', json={"type":"company","taxpayer_type":"small_scale",
        "urban_tax_rate_tier":"city","name":"虚构下钻隔离账","code":"TRACE-SCOPE-OTHER"},headers=headers())
    assert other.status_code == 200, other.text
    owner = get_account_id()
    anchor = f"{version['report_type']}:{version['period_start']}:{version['period_end']}"
    params = {'statement':'income_statement','line':'IS-14','column':'period_amount'}
    routes = [
        ('/api/report-trace',dict(params,anchor_key=anchor),None),
        (f"/api/report-versions/{version['id']}/trace",params,version['id']),
    ]
    db.rollback()
    before = _snapshot(db)
    db.rollback()
    for route, query, expected_version in routes:
        result = client.get(route, params=query, headers=headers(owner))
        assert result.status_code == 200, result.text
        got = result.json()
        assert got['statement'] == params['statement']
        assert got['line']['code'] == params['line'] and got['line']['row'] == 14
        assert got['column'] == params['column']
        assert got['anchor_key'] == anchor and got['version_id'] == expected_version
        assert got['period'] == f"{version['period_start']}~{version['period_end']}"
        assert got['amount'] == '0.00'
    disallowed = client.get(routes[1][0], params=params, headers=headers(other.json()['id']))
    assert disallowed.status_code == 404, disallowed.text
    invalid = client.get(routes[0][0], params=dict(routes[0][1],line='IS-999'), headers=headers(owner))
    assert invalid.status_code == 422, invalid.text
    db.rollback()
    assert _snapshot(db) == before
