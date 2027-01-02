"""#30 T1/T2 报表预检 API：累计衔接、0.01、跨表桥、年初与导出前置门。"""

from helpers import make_headers
from models_reporting import ReportWarning
from tests.fixtures.report_xls_template import build_template
from tests.fixtures.report_export_preconditions import save_prior_year_for_export

HEADERS = make_headers(operator='user', account_id=1)
ANCHOR = 'quarterly:2026-07-01:2026-09-30'
Q2_EXPENSE = '24758.42'
Q3_EXPENSE = '2123.89'


def _report(client, date_str='2026-09-30', report_type='quarterly'):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': report_type, 'date': date_str},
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
        "functional_category": '管理费用',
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
        assert second['refresh'] == {'created': 0, 'updated': len(second['warning_ids']),
                           'closed': 0}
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
        # 累计衔接差额为 0 不写警告；年初余额无上年度版本时仍待确认（T2）。
        assert db.query(ReportWarning).filter_by(check_code='cumulative_bridge').count() == 0
        opening = next(item for item in result['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending'
        assert [row.check_code for row in _warning_rows(db)] == ['opening_balance_check']

    def test_annual_report_skips_cumulative_bridge(self, client, db):
        result = _precheck(client, anchor_key='annual:2026-01-01:2026-12-31')
        assert not [item for item in result['checks']
                    if item['check_code'] == 'cumulative_bridge']
        assert result['counts']['total'] == len(result['checks'])
        assert result['skip_reason']
        assert {item['check_code'] for item in result['checks']} >= {
            'unallocated_profit_bridge', 'opening_balance_check'}


def _preview(client, date_str='2026-09-30', report_type='quarterly'):
    return client.post('/api/export/cwbb-xqykjzz/preview',
                       data={'report_type': report_type, 'date': date_str},
                       files={'template': ('模板.xls', build_template())}, headers=HEADERS)


def _export(client, fingerprint):
    return client.post('/api/export/cwbb-xqykjzz',
                       data={'report_type': 'quarterly', 'date': '2026-09-30',
                             'expected_fingerprint': fingerprint},
                       files={'template': ('模板.xls', build_template())}, headers=HEADERS)


def _create_warning(client, category='pending_confirm', row_code='IS-14',
                    current_value='100.00', expected_value='99.99',
                    source_text='外部页面四舍五入尾差'):
    response = client.post('/api/report-warnings', json={
        'source': 'external_tax_page', 'report_type': 'quarterly',
        'period_start': '2026-07-01', 'period_end': '2026-09-30',
        'anchor_key': ANCHOR, 'source_url': 'https://example.invalid/tax',
        'source_date': '2026-10-27',
        'item': {
            'row_code': row_code, 'column_code': 'cumulative_amount',
            'field_label': '管理费用', 'current_value': current_value,
            'expected_value': expected_value, 'unit': '元',
            'source_text': source_text, 'category': category,
        },
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['created'][0]


def _warning(client, warning_id):
    response = client.get('/api/report-warnings', params={'anchor_key': ANCHOR},
                          headers=HEADERS)
    assert response.status_code == 200, response.text
    return next(item for item in response.json()['items'] if item['id'] == warning_id)


def _decide(client, warning_id, decision, reason):
    warning = _warning(client, warning_id)
    response = client.post(f'/api/report-warnings/{warning_id}/decision', json={
        'warning_id': warning_id, 'expected_revision': warning['decision_revision'],
        'expected_fingerprint': warning['fingerprint'],
        'decision': decision, 'reason': reason,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _confirm_explanation(client, warning_id):
    preview = client.post('/api/report-explanations/draft',
                          json={'warning_id': warning_id}, headers=HEADERS)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    created = client.post('/api/report-explanations', json={
        'target_key': body['target_key'], 'title': body['title'],
        'body_markdown': body['body_markdown'], 'body_plain': body['body_plain'],
        'warning_id': warning_id, 'rule_ids': body['rule_ids'],
        'source_refs': body['source_refs'],
    }, headers=HEADERS)
    assert created.status_code == 200, created.text
    draft = created.json()
    confirmed = client.post(f"/api/report-explanations/{draft['id']}/confirm", json={
        'explanation_id': draft['id'], 'expected_revision': draft['revision'],
    }, headers=HEADERS)
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.json()


class TestCashFlowRollingBalance:
    def test_default_date_with_opening_bank_does_not_block_on_cash_balance_rows(self, client, db):
        # 业务日期固定：期初 2026-01-01、报表期间 2026-09-30。
        # 原写法用 date.today() 同时派生两者，跨年后语义随日历改变。
        opening = client.post('/api/opening-balances', json={
            "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
            'date': '2026-01-01', 'bank_balance': '1.00', 'paid_in_capital': '1.00',
        }, headers=HEADERS)
        assert opening.status_code == 200, opening.text
        report = _report(client, '2026-09-30', 'monthly')
        assert report['precheck']['ready'] is True
        anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"

        preview = _precheck(client, anchor_key=anchor)
        assert not [item for item in preview['checks'] if item['line_code'] in ('CF-21', 'CF-22')]
        assert not [item for item in preview['checks'] if item['level'] == 'must_fix']
        assert _check(preview, 'CF-20')['level'] == 'passed'

        _refresh(client, anchor_key=anchor)
        rows = _warning_rows(db)
        assert not [row for row in rows if row.check_code == 'cumulative_bridge']
        assert [row.check_code for row in rows] == ['opening_balance_check']

        # 导出门只剩年初待确认；现金余额滚动行不产生额外阻断，也不放宽门本身。
        gate = _preview(client, '2026-09-30', 'monthly').json()
        assert gate['ready'] is False
        assert [item.get('check_code') for item in gate['gate']['blockers']] == [
            'opening_balance_check']


class TestT2ExportGateLifecycle:
    def test_open_must_fix_then_explainable_then_confirmed_then_export(self, client):
        save_prior_year_for_export(client, HEADERS)
        warning_id = _create_warning(client, category='must_fix')

        blocked = _preview(client)
        assert blocked.status_code == 200, blocked.text
        data = blocked.json()
        assert data['ready'] is False
        assert data['gate']['ready'] is False
        blocker = next(item for item in data['gate']['blockers']
                       if item.get('warning_id') == warning_id)
        assert blocker['status'] == 'open'

        refused = _export(client, data['fingerprint'])
        assert refused.status_code == 422, refused.text
        assert refused.json()['error']['code'] == 'REPORT_NOT_READY'

        _decide(client, warning_id, 'explainable', '外部提示已核对，差异可解释')
        waiting = _preview(client)
        assert waiting.json()['ready'] is False
        messages = ' '.join(item['message'] for item in waiting.json()['gate']['blockers'])
        assert '已确认的说明草稿' in messages

        _confirm_explanation(client, warning_id)
        passed = _preview(client)
        assert passed.json()['ready'] is True, passed.json()['gate']
        exported = _export(client, passed.json()['fingerprint'])
        assert exported.status_code == 200, exported.text

    def test_waive_requires_reason_and_then_allows_export(self, client):
        """waive 必须给原因：空原因拒，给了原因才放行导出。

        原来只走「带原因 → ready」，没有负向断言，
        名字里的 requires_reason 完全没被钉住。
        """
        save_prior_year_for_export(client, HEADERS)
        warning_id = _create_warning(client, category='pending_confirm', row_code='IS-1')

        # 负向：空原因 / 纯空白都不能 waive
        for blank_reason in ('', '   '):
            warning = _warning(client, warning_id)
            response = client.post(f'/api/report-warnings/{warning_id}/decision', json={
                'warning_id': warning_id,
                'expected_revision': warning['decision_revision'],
                'expected_fingerprint': warning['fingerprint'],
                'decision': 'waive', 'reason': blank_reason,
            }, headers=HEADERS)
            assert response.status_code == 422, \
                f"空原因 {blank_reason!r} 不该放行：{response.text}"
            # 空原因是字段级必填校验，落 VALIDATION_ERROR（不是契约级拒绝）
            assert response.json()['error']['code'] == 'VALIDATION_ERROR'

        # 正向：给了原因才放行
        _decide(client, warning_id, 'waive', '该提示属于上期，已保留说明')
        preview = _preview(client)
        assert preview.json()['ready'] is True, preview.json()['gate']

    def test_external_over_cent_cannot_be_explained_or_waived(self, client):
        warning_id = _create_warning(
            client, current_value='100.00', expected_value='90.00',
            source_text='外部页面提示')
        for decision in ('explainable', 'waive'):
            warning = _warning(client, warning_id)
            response = client.post(f'/api/report-warnings/{warning_id}/decision', json={
                'warning_id': warning_id, 'expected_revision': warning['decision_revision'],
                'expected_fingerprint': warning['fingerprint'],
                'decision': decision, 'reason': '试图按尾差放行',
            }, headers=HEADERS)
            assert response.status_code == 422, response.text
            assert response.json()['error']['code'] == 'REPORT_CONTRACT_INVALID'


class TestLiveMustFixGate:
    def test_unrefreshed_cumulative_mismatch_blocks_export(self, client):
        _seed_missing_q2(client)
        preview = _preview(client)
        data = preview.json()
        assert data['ready'] is False
        assert any(item['kind'] == 'live_check'
                   and item['code'] == 'cumulative_bridge'
                   for item in data['gate']['blockers'])
        refused = _export(client, data['fingerprint'])
        assert refused.status_code == 422, refused.text
        assert refused.json()['error']['code'] == 'REPORT_NOT_READY'


class TestOpeningBalanceGate:
    def test_pending_opening_warning_blocks_export_until_decision(self, client, db):
        from models_finance import AccountMove, AccountMoveLine
        from models_todos import TodoDecision

        # 保存/读取快照不是正式导出。当前账面自身已相符，但缺上年版本仍待核。
        report = _report(client)
        assert report['precheck']['ready'] is True
        version = _save_version(client, '2026-09-30', '保存待核历史快照')
        check = _precheck(client, anchor_key=ANCHOR)
        opening = next(item for item in check['checks'] if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending' and opening['warning_id'] is None
        assert _warning_rows(db) == []
        before_facts = tuple(db.query(model).count() for model in (AccountMove, AccountMoveLine, TodoDecision))

        # 不刷新就拒绝；用刚取得的预检指纹实调正式导出，而非仅断 UI 标签。
        unrefreshed = _preview(client)
        assert unrefreshed.status_code == 200, unrefreshed.text
        data = unrefreshed.json()
        assert data['gate']['report_ready'] is True
        assert data['ready'] is False
        assert data['gate']['warning_count'] == 0
        assert any(item['kind'] == 'live_check' and item['check_code'] == 'opening_balance_check'
                   and item['row_code'] == 'BS-0' and item['level'] == 'pending'
                   for item in data['gate']['blockers'])
        refused = _export(client, data['fingerprint'])
        assert refused.status_code == 422, refused.text
        assert refused.json()['error']['code'] == 'REPORT_NOT_READY'
        assert _warning_rows(db) == []
        assert tuple(db.query(model).count() for model in (AccountMove, AccountMoveLine, TodoDecision)) == before_facts

        version_path = f"/api/report-versions/{version['id']}"
        historical = client.get(version_path, headers=HEADERS)
        assert historical.status_code == 200, historical.text
        assert historical.json()['snapshot'] == version['snapshot']
        retained_preview = client.post(version_path + '/export/preview',
            files={'template': ('模板.xls', build_template())}, headers=HEADERS)
        assert retained_preview.status_code == 200, retained_preview.text
        assert retained_preview.json()['ready'] is False
        retained_export = client.post(version_path + '/export',
            files={'template': ('模板.xls', build_template())},
            data={'expected_fingerprint': retained_preview.json()['fingerprint']}, headers=HEADERS)
        assert retained_export.status_code == 422, retained_export.text
        assert retained_export.json()['error']['code'] == 'REPORT_NOT_READY'
        assert _warning_rows(db) == []

        refreshed = _refresh(client, anchor_key=ANCHOR)
        opening = next(item for item in refreshed['checks']
                       if item['check_code'] == 'opening_balance_check')
        assert opening['level'] == 'pending'
        row = next(item for item in _warning_rows(db)
                   if item.check_code == 'opening_balance_check')
        assert row.category == 'pending_confirm' and row.status == 'open'
        warning_id = row.id
        preview = _preview(client)
        assert preview.status_code == 200, preview.text
        data = preview.json()
        assert data['ready'] is False
        assert any(item.get('warning_id') == warning_id and item.get('check_code') == 'opening_balance_check'
                   for item in data['gate']['blockers'])
        refused = _export(client, data['fingerprint'])
        assert refused.status_code == 422, refused.text
        assert refused.json()['error']['code'] == 'REPORT_NOT_READY'

        _decide(client, warning_id, 'waive', '合成账上一年没有业务及保存版本，已核对年初金额')
        allowed = _preview(client)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()['ready'] is True, allowed.json()['gate']
        exported = _export(client, allowed.json()['fingerprint'])
        assert exported.status_code == 200, exported.text[:200]
        _refresh(client, anchor_key=ANCHOR)
        assert _warning(client, warning_id)['status'] == 'waived'
        allowed_again = _preview(client)
        assert allowed_again.status_code == 200, allowed_again.text
        assert allowed_again.json()['ready'] is True, allowed_again.json()['gate']
        assert _export(client, allowed_again.json()['fingerprint']).status_code == 200

        # 上年真实版本到位后同一核对变为相符；无须刷新来取得已相符结论。
        save_prior_year_for_export(client, HEADERS)
        passed = _precheck(client, anchor_key=ANCHOR)
        assert next(item for item in passed['checks'] if item['check_code'] == 'opening_balance_check')['level'] == 'passed'
        matched = _preview(client)
        assert matched.status_code == 200, matched.text
        assert matched.json()['ready'] is True, matched.json()['gate']

        # 真实补记上年度未付款费用，使年初与已存上年末版本不再一致。
        # 旧“没有上年版本”的豁免不允许掩盖新差额；先不刷新再刷新同样拒绝。
        _expense(client, '100.00', '2025-12-15')
        changed = _precheck(client, anchor_key=ANCHOR)
        actual = [item for item in changed['checks']
                  if item['check_code'] == 'opening_balance_check' and item['level'] == 'must_fix']
        assert actual and any(abs(float(item['difference'])) == 100.00 for item in actual)
        assert all(item['warning_id'] is None for item in actual)
        blocked = _preview(client)
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()['ready'] is False
        assert any(item['kind'] == 'live_check' and item['check_code'] == 'opening_balance_check'
                   and item['level'] == 'must_fix' for item in blocked.json()['gate']['blockers'])
        denied = _export(client, blocked.json()['fingerprint'])
        assert denied.status_code == 422, denied.text
        assert denied.json()['error']['code'] == 'REPORT_NOT_READY'
        _refresh(client, anchor_key=ANCHOR)
        blocked_again = _preview(client)
        assert blocked_again.status_code == 200, blocked_again.text
        assert blocked_again.json()['ready'] is False
        assert any(item.get('warning_id') and item.get('check_code') == 'opening_balance_check'
                   and item.get('category') == 'must_fix' for item in blocked_again.json()['gate']['blockers'])
        denied_again = _export(client, blocked_again.json()['fingerprint'])
        assert denied_again.status_code == 422, denied_again.text
        assert denied_again.json()['error']['code'] == 'REPORT_NOT_READY'

        historical = client.get(version_path, headers=HEADERS)
        assert historical.status_code == 200, historical.text
        assert historical.json()['snapshot'] == version['snapshot']


class TestReusedChecks:
    def test_inventory_classification_issue_becomes_internal_warning(self, client, db):
        opening = client.post('/api/opening-balances', json={
            "cash_balance": 0, "bank_balance": 0, "accounts_receivable": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
            'date': '2026-01-01', 'inventory_value': '113.00',
            'paid_in_capital': '113.00',
        }, headers=HEADERS)
        assert opening.status_code == 200, opening.text
        report = _report(client)
        assert report['precheck']['ready'] is False
        assert any(issue['code'] == 'inventory_classification_missing'
                   for issue in report['precheck']['issues'])

        refreshed = _refresh(client, anchor_key=ANCHOR)
        inventory = next(item for item in refreshed['checks']
                         if item['check_code'] == 'inventory_classification_missing')
        assert inventory['level'] == 'must_fix'
        assert inventory['warning_id'] is not None
        warning = db.query(ReportWarning).filter_by(id=inventory['warning_id']).one()
        assert warning.source == 'internal_check'
        assert warning.check_code == 'inventory_classification_missing'
        assert warning.row_code == 'BS-9'

        preview = _preview(client)
        data = preview.json()
        assert data['ready'] is False
        codes = {item.get('code') for item in data['gate']['blockers']
                 if item.get('kind') == 'report_precheck'}
        assert 'inventory_classification_missing' in codes

    def test_quarterly_asset_metrics_are_reused_not_duplicated(self, client):
        report = _report(client)
        assert isinstance(report.get('asset_quarters'), list)
        result = _precheck(client, anchor_key=ANCHOR)
        assert not [item for item in result['checks']
                    if 'asset' in item['check_code']]

    def test_wan_unit_warning_keeps_difference_and_policy(self, client):
        response = client.post('/api/report-warnings', json={
            'source': 'external_tax_page', 'report_type': 'quarterly',
            'period_start': '2026-07-01', 'period_end': '2026-09-30',
            'anchor_key': ANCHOR,
            'item': {
                'row_code': 'IS-1', 'column_code': 'cumulative_amount',
                'field_label': '营业收入', 'current_value': '1.0001',
                'expected_value': '1.0000', 'unit': '万元',
                'source_text': '外部页面以万元显示', 'category': 'pending_confirm',
            },
        }, headers=HEADERS)
        assert response.status_code == 200, response.text
        warning_id = response.json()['created'][0]
        warning = _warning(client, warning_id)
        # 万元换算到元后差 1.00 元，超过 0.01，按 D1 必须修正，而不是尾差放行。
        assert warning['difference'] == '1.00'
        assert warning['difference_policy']['level'] == 'must_fix'
        assert '超过 0.01' in warning['difference_policy']['reason']
