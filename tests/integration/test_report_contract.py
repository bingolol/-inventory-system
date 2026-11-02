"""#38 共享契约 API 全链路：警告 → 决定 → 草稿 → 下钻。

#171 顺序耦合已拆：每条用例需要的警告行由类级 fixture 自己造，不再依赖
"上一条用例留下的数据 + 整文件同 worker"。单条跑与整文件跑必须同结果。
"""
import pytest
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers

HEADERS = make_headers('user')
ANCHOR = 'monthly:2026-09-01:2026-09-30'

# BS-39 警告行的导入载荷：fixture 与去重用例共用同一份，避免两处字段漂
BS39_IMPORT = {
    'source': 'internal_check', 'report_type': 'monthly',
    'period_start': '2026-09-01', 'period_end': '2026-09-30',
    'anchor_key': ANCHOR,
    'items': [{
        'row_code': 'BS-39', 'column_code': 'end_amount', 'field_label': '其他应付款',
        'current_value': '200', 'expected_value': '200.00', 'unit': '元',
        'category': 'verify',
    }],
}


@pytest.fixture(scope='class')
def bs39_warning(client):
    """本类的前置：导入一条 BS-39 警告行并返回它（导入端按指纹去重，重复调用安全）。"""
    created = client.post('/api/report-warnings/import', json=BS39_IMPORT, headers=HEADERS)
    assert created.status_code == 200, created.text
    listed = client.get('/api/report-warnings', params={'anchor_key': ANCHOR}, headers=HEADERS)
    assert listed.status_code == 200, listed.text
    return next(row for row in listed.json()['items'] if row['row_code'] == 'BS-39')


class TestReportContractAPI:
    def test_warning_decision_draft_and_trace_share_ids(self, client):
        created = client.post('/api/report-warnings', json={
            'source': 'external_tax_page', 'report_type': 'monthly',
            'period_start': '2026-09-01', 'period_end': '2026-09-30',
            'anchor_key': ANCHOR, 'source_url': 'https://example.invalid/tax',
            'source_date': '2026-10-27',
            'item': {
                'row_code': 'BS-36', 'column_code': 'end_amount', 'field_label': '应交税费',
                'current_value': '0.00', 'expected_value': '0.00', 'unit': '元',
                'source_text': '外部页面提示待核对', 'category': 'pending_confirm',
            },
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        warning_id = created.json()['created'][0]

        listed = client.get('/api/report-warnings', params={'anchor_key': ANCHOR}, headers=HEADERS)
        assert listed.status_code == 200, listed.text
        warning = next(row for row in listed.json()['items'] if row['id'] == warning_id)
        assert warning['status'] == 'open'

        decision = client.post(f'/api/report-warnings/{warning_id}/decision', json={
            'warning_id': warning_id, 'expected_revision': 0,
            'expected_fingerprint': warning['fingerprint'],
            'decision': 'verify', 'reason': '核对外部页面所属期',
            'rule_ids': ['RULE-PENDING'],
        }, headers=HEADERS)
        assert decision.status_code == 200, decision.text
        assert decision.json()['warning']['status'] == 'decided'

        draft = client.post('/api/report-explanations', json={
            'target_key': 'balance_sheet:BS-36', 'title': '应交税费说明',
            'body_markdown': '按申报快照与总账核对', 'warning_id': warning_id,
            'rule_ids': ['RULE-PENDING'],
        }, headers=HEADERS)
        assert draft.status_code == 200, draft.text
        draft_id = draft.json()['id']
        assert draft.json()['status'] == 'draft'

        confirmed = client.post(f'/api/report-explanations/{draft_id}/confirm', json={
            'explanation_id': draft_id, 'expected_revision': 1,
        }, headers=HEADERS)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['status'] == 'confirmed'

        trace = client.get('/api/report-trace', params={
            'anchor_key': ANCHOR, 'statement': 'balance_sheet', 'line': 'BS-36',
        }, headers=HEADERS)
        assert trace.status_code == 200, trace.text
        data = trace.json()
        assert data['line']['code'] == 'BS-36'
        assert data['anchor_key'] == ANCHOR
        assert any(item['id'] == warning_id for item in data['warnings'])
        assert any(item['id'] == draft_id for item in data['explanation_drafts'])
        # 场景实测 coverage 为 unknown（warning+draft 不足以判定 partial，#122 钉实测值）
        assert data['coverage_status'] == 'unknown'

    def test_target_only_explanation_saved_listed_and_confirmed(self, client):
        created = client.post('/api/report-explanations', json={
            'target_key': 'balance_sheet:BS-36', 'title': '应交税费数字解释',
            'body_plain': '金额来自账面组成项；未解释余额单列。', 'anchor_key': ANCHOR,
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        draft = created.json()
        assert draft['warning_id'] is None
        assert draft['baseline_decision_id'] is None
        assert draft['target_key'] == 'balance_sheet:BS-36'

        listed = client.get('/api/report-explanations', params={'anchor_key': ANCHOR},
                            headers=HEADERS)
        assert listed.status_code == 200, listed.text
        assert any(item['id'] == draft['id'] for item in listed.json()['items'])

        confirmed = client.post(f"/api/report-explanations/{draft['id']}/confirm", json={
            'explanation_id': draft['id'], 'expected_revision': draft['revision'],
        }, headers=HEADERS)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['status'] == 'confirmed'

    def test_warning_import_dedup_and_baseline_list(self, client, bs39_warning):
        """fixture 已导入一次；同一份载荷再导一次必须整条判重，不产生第二行。"""
        assert bs39_warning['row_code'] == 'BS-39'

        again = client.post('/api/report-warnings/import', json=BS39_IMPORT, headers=HEADERS)
        assert again.status_code == 200, again.text
        assert again.json()['created'] == []
        assert len(again.json()['duplicates']) == 1

        rows = client.get('/api/report-warnings', params={'anchor_key': ANCHOR},
                          headers=HEADERS).json()['items']
        assert sum(1 for row in rows if row['row_code'] == 'BS-39') == 1

        baselines = client.get('/api/report-baselines', headers=HEADERS)
        assert baselines.status_code == 200, baselines.text
        assert 'items' in baselines.json()

        baselines = client.get('/api/report-baselines', headers=HEADERS)
        assert baselines.status_code == 200, baselines.text
        assert 'items' in baselines.json()

    def test_mcp_reads_same_warning_and_trace(self, client, bs39_warning):
        from mcp_server import tools
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
        listed = tools.TOOL_HANDLERS['list_report_warnings']({'anchor_key': ANCHOR})
        assert listed['items']
        warning_id = bs39_warning['id']
        assert warning_id in [row['id'] for row in listed['items']]
        trace = tools.TOOL_HANDLERS['get_number_trace']({
            'anchor_key': ANCHOR, 'statement': 'balance_sheet', 'line': 'BS-39',
        })
        assert trace['line']['code'] == 'BS-39'
        assert any(row['id'] == warning_id for row in trace['warnings'])
        with pytest.raises(BusinessError) as mismatch:
            tools.TOOL_HANDLERS['get_number_trace']({
                'anchor_key': ANCHOR, 'statement': 'balance_sheet', 'line': 'BS-39',
                'account_id': 999999,
            })
        assert mismatch.value.code == ErrorCode.ACCOUNT_MISMATCH

    def test_mcp_write_decision_uses_same_todo_service(self, client):
        from mcp_server import tools
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
        created = client.post('/api/report-warnings', json={
            'source': 'user_note', 'report_type': 'monthly',
            'period_start': '2026-09-01', 'period_end': '2026-09-30',
            'anchor_key': ANCHOR,
            'item': {'row_code': 'BS-9', 'column_code': 'end_amount',
                     'field_label': '存货', 'current_value': '0', 'expected_value': '0',
                     'unit': '元', 'category': 'pending_confirm'},
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        warning_id = created.json()['created'][0]
        warning = next(row for row in client.get(
            '/api/report-warnings', params={'anchor_key': ANCHOR}, headers=HEADERS,
        ).json()['items'] if row['id'] == warning_id)
        result = tools.TOOL_HANDLERS['decide_report_warning']({
            'warning_id': warning_id, 'expected_revision': 0,
            'expected_fingerprint': warning['fingerprint'],
            'decision': 'verify', 'reason': 'MCP 核对外部页面',
        })
        assert result['warning']['status'] == 'decided'
        assert result['decision_revision'] == 1
