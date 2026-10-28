"""#30 T1 累计衔接预检 API：只读 GET、显式刷新、警告决定保留。"""
from helpers import make_headers
from models_reporting import ReportWarning

HEADERS = make_headers(operator='user', account_id=1)
ANCHOR = 'quarterly:2026-07-01:2026-09-30'
Q2_EXPENSE = '24758.42'
Q3_EXPENSE = '2123.89'


def _report(client, date_str='2026-09-30'):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': date_str},
                          headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _save_version(client, date_str='2026-03-31', note='累计预检上期版本'):
    report = _report(client, date_str)
    response = client.post('/api/report-versions', json={
        'report_type': 'quarterly', 'date': date_str, 'basis_note': note,
        'expected_fingerprint': report['prepared_fingerprint'],
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _expense(client, amount, expense_date):
    response = client.post('/api/expenses', json={
        'category': '房租', 'amount': amount, 'expense_date': expense_date,
        'payment_method': 'company', 'payment_status': 'unpaid',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _precheck(client, **params):
    response = client.get('/api/report-precheck', params=params, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _refresh(client, **params):
    response = client.post('/api/report-precheck/refresh', json=params, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _warning_rows(db):
    db.rollback()
    return db.query(ReportWarning).order_by(ReportWarning.id).all()


def _check(result, line_code):
    return next(item for item in result['checks'] if item['line_code'] == line_code)


def _seed_missing_q2(client):
    _save_version(client)
    _expense(client, Q2_EXPENSE, '2026-05-10')
    _expense(client, Q3_EXPENSE, '2026-08-10')


class TestGetAndRefresh:
    def test_get_is_read_only_and_refresh_upserts_stable_warnings(self, client, db):
        _seed_missing_q2(client)

        preview = _precheck(client, anchor_key=ANCHOR)
        assert preview['prior_source'] == 'saved_version'
        assert preview['prior_source_label'] == '同属期前一保存版本'
        assert preview['missing_periods'] == [{
            'period_start': '2026-04-01', 'period_end': '2026-06-30',
            'label': '2026年第2季度',
        }]
        expense = _check(preview, 'IS-14')
        assert expense['period_amount'] == '2123.89'
        assert expense['cumulative_amount'] == '26882.31'
        assert expense['prior_amount'] == '0.00'
        assert expense['difference'] == '24758.42'
        assert expense['level'] == 'must_fix'
        assert '2026年第2季度' in expense['message']
        assert preview['counts']['must_fix'] >= 1
        assert _warning_rows(db) == []

        first = _refresh(client, anchor_key=ANCHOR)
        expense = _check(first, 'IS-14')
        warning_id = expense['warning_id']
        assert warning_id is not None
        assert first['warning_ids']
        assert first['refreshed'] is True
        warnings = _warning_rows(db)
        assert {row.id for row in warnings} == set(first['warning_ids'])
        row = next(item for item in warnings if item.id == warning_id)
        assert row.source == 'internal_check'
        assert row.check_code == 'cumulative_bridge'
        assert row.row_code == 'IS-14'
        assert row.column_code == 'cumulative_amount'
        assert row.seen_count == 1

        # GET 不写库，只回挂已有警告编号。
        count_before = len(_warning_rows(db))
        after_get = _precheck(client, anchor_key=ANCHOR)
        assert _check(after_get, 'IS-14')['warning_id'] == warning_id
        assert len(_warning_rows(db)) == count_before

        second = _refresh(client, anchor_key=ANCHOR)
        assert _check(second, 'IS-14')['warning_id'] == warning_id
        assert second['refresh'] == {'created': 0, 'updated': len(second['warning_ids'])}
        assert len(_warning_rows(db)) == count_before
        assert next(item for item in _warning_rows(db) if item.id == warning_id).seen_count == 2


class TestDecisionSurvivesRefresh:
    def test_decision_survives_value_change_and_precheck_does_not_change_books(self, client, db):
        _seed_missing_q2(client)
        refreshed = _refresh(client, anchor_key=ANCHOR)
        warning_id = _check(refreshed, 'IS-14')['warning_id']

        listed = client.get('/api/report-warnings', params={'anchor_key': ANCHOR},
                            headers=HEADERS)
        assert listed.status_code == 200, listed.text
        warning = next(item for item in listed.json()['items'] if item['id'] == warning_id)
        decision = client.post(f'/api/report-warnings/{warning_id}/decision', json={
            'warning_id': warning_id, 'expected_revision': 0,
            'expected_fingerprint': warning['fingerprint'],
            'decision': 'explainable',
            'reason': '上期保存版本缺少第二季度，保留差异待补',
        }, headers=HEADERS)
        assert decision.status_code == 200, decision.text
        assert decision.json()['warning']['category'] == 'explainable'

        preview = client.post('/api/report-explanations/draft', json={
            'warning_id': warning_id, 'extra_note': '上期保存版本缺少第二季度',
        }, headers=HEADERS)
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert '26882.31' in body['body_plain']
        assert '2123.89' in body['body_plain']
        draft = client.post('/api/report-explanations', json={
            'target_key': body['target_key'], 'title': body['title'],
            'body_markdown': body['body_markdown'], 'body_plain': body['body_plain'],
            'warning_id': warning_id, 'rule_ids': body['rule_ids'],
            'source_refs': body['source_refs'],
        }, headers=HEADERS)
        assert draft.status_code == 200, draft.text

        _expense(client, '100.00', '2026-05-20')
        changed = _report(client)['prepared_fingerprint']
        moves_after_expense = client.get('/api/finance/journal/moves',
                                         headers=HEADERS).json()['total']

        third = _refresh(client, anchor_key=ANCHOR)
        expense = _check(third, 'IS-14')
        assert expense['warning_id'] == warning_id
        assert expense['level'] == 'explainable'
        assert expense['current_value'] == '26982.31'
        assert expense['expected_value'] == '2123.89'

        row = next(item for item in _warning_rows(db) if item.id == warning_id)
        assert str(row.current_value) == '26982.3100'
        assert str(row.expected_value) == '2123.8900'
        assert row.category == 'explainable'
        assert row.status == 'decided'
        assert row.seen_count == 2

        # 预检与刷新都不改账。
        assert _report(client)['prepared_fingerprint'] == changed
        assert client.get('/api/finance/journal/moves',
                          headers=HEADERS).json()['total'] == moves_after_expense


class TestVersionAndValidation:
    def test_saved_version_scope_and_parameter_validation(self, client, db):
        _seed_missing_q2(client)
        report = _report(client)
        saved = client.post('/api/report-versions', json={
            'report_type': 'quarterly', 'date': '2026-09-30',
            'basis_note': '预检版本快照', 'expected_fingerprint': report['prepared_fingerprint'],
        }, headers=HEADERS)
        assert saved.status_code == 200, saved.text

        by_version = _precheck(client, version_id=saved.json()['id'])
        assert by_version['version_id'] == saved.json()['id']
        assert by_version['anchor_key'] == ANCHOR
        assert _check(by_version, 'IS-14')['difference'] == '24758.42'

        missing = client.get('/api/report-precheck', headers=HEADERS)
        assert missing.status_code == 422
        both = client.get('/api/report-precheck', params={
            'version_id': saved.json()['id'], 'anchor_key': ANCHOR,
        }, headers=HEADERS)
        assert both.status_code == 422


class TestNoWarningCases:
    def test_first_period_uses_year_start_and_zero_difference_writes_nothing(self, client, db):
        _expense(client, '100.00', '2026-02-10')
        result = _refresh(client, anchor_key='quarterly:2026-01-01:2026-03-31')
        assert result['prior_source'] == 'year_start'
        assert _check(result, 'IS-14')['difference'] == '0.00'
        assert _check(result, 'IS-14')['level'] == 'passed'
        assert result['warning_ids'] == []
        assert _warning_rows(db) == []

    def test_annual_report_skips_cumulative_bridge(self, client, db):
        result = _precheck(client, anchor_key='annual:2026-01-01:2026-12-31')
        assert result['checks'] == []
        assert result['counts'] == {'passed': 0, 'pending': 0, 'must_fix': 0,
                                    'explainable': 0, 'total': 0}
        assert result['skip_reason']
