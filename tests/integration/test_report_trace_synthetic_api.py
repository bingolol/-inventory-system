"""虚拟警告行的 HTTP 接口：下钻与说明草稿不再按报表第 0 行查找。"""
from services import report_contract

ANCHOR = 'monthly:2026-09-01:2026-09-30'


def _warning(db):
    warning, _created = report_contract.upsert_internal_warning(
        db, 1, anchor=ANCHOR, report_type='monthly',
        period_start='2026-09-01', period_end='2026-09-30', version_id=None,
        check_code='missing_depreciation', row_code='IS-0', column_code='end_amount',
        field_label='联想Q7显示器', current_value=None, expected_value=None,
        source_text='缺少折旧流水：2026-07、2026-08；请审阅资产并通过正式计提入口处理',
        category='must_fix',
    )
    db.commit()
    return warning


def test_synthetic_warning_trace_api_uses_warning_source(client, db):
    warning = _warning(db)
    response = client.get('/api/report-trace', params={
        'anchor_key': ANCHOR,
        'statement': 'income_statement',
        'line': 'IS-0',
        'column': 'end_amount',
        'warning_id': warning.id,
    }, headers={'X-Account-ID': '1'})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['line']['code'] == 'IS-0'
    assert payload['line']['label'] == '联想Q7显示器'
    assert payload['amount'] is None
    assert payload['coverage_status'] == 'unknown'
    assert payload['synthetic_warning'] is True
    assert '缺少折旧流水' in payload['source_summary']


def test_synthetic_warning_draft_api_does_not_use_line_zero(client, db):
    warning = _warning(db)
    response = client.post(
        '/api/report-explanations/draft',
        json={'warning_id': warning.id},
        headers={'X-Account-ID': '1'},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert '第0行' not in payload['title']
    assert '联想Q7显示器' in payload['title']
    assert '缺少折旧流水' in payload['body_plain']
    assert payload['target_key'] == 'income_statement:IS-0'


def test_synthetic_warning_draft_can_be_saved(client, db):
    warning = _warning(db)
    response = client.post(
        '/api/report-explanations',
        json={
            'target_key': 'income_statement:IS-0',
            'title': '联想Q7显示器（折旧缺期）差异说明',
            'body_plain': '内部校验提示：缺少折旧流水，需按正式计提入口处理。',
            'warning_id': warning.id,
        },
        headers={'X-Account-ID': '1'},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['target_key'] == 'income_statement:IS-0'
    assert payload['warning_id'] == warning.id
    assert payload['status'] == 'draft'
