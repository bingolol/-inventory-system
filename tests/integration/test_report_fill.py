"""#29 照填清单、警告翻译与说明草稿 API 全链路。"""
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers

HEADERS = make_headers(operator='user', account_id=get_account_id())
ANCHOR = 'quarterly:2026-07-01:2026-09-30'
WARNING_TEXT = """项目\t本年累计\t本期\t上期累计\t结果
营业收入\t34011.03\t2123.89\t7128.72\t不相等
税金及附加\t56.86\t9.66\t2.49\t不相等
销售费用\t3,500.00\t0.00\t0.00\t不相等
管理费用\t22670.17\t4391.88\t6848.90\t不相等；与明细复核6,848.80也有0.10差异
财务费用\t143.83\t-4.34\t149.40\t不相等
其中：利息费用\t-6.17\t-4.34\t0.00\t不相等
营业外支出\t3.98\t0.00\t0.00\t不相等
其中：税收滞纳金\t3.98\t0.00\t0.00\t不相等
所得税费用\t381.81\t-113.67\t0.00\t不相等"""


def _report(client):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': 'quarterly', 'date': '2026-09-30'},
                          headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _line(report, statement, line_no):
    return next(row for row in report[statement] if row['line_no'] == line_no)


def _translate(client, text=WARNING_TEXT, source='external_tax_page'):
    response = client.post('/api/report-warnings/translate', json={
        'report_type': 'quarterly', 'period_start': '2026-07-01',
        'period_end': '2026-09-30', 'anchor_key': ANCHOR,
        'source': source, 'source_url': 'https://example.invalid/tax',
        'source_date': '2026-10-27', 'unit': '元', 'raw_text': text,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _import(client, items, source='external_tax_page'):
    payload = {
        'source': source, 'report_type': 'quarterly',
        'period_start': '2026-07-01', 'period_end': '2026-09-30',
        'anchor_key': ANCHOR, 'source_url': 'https://example.invalid/tax',
        'source_date': '2026-10-27',
        'items': [{
            'row_code': item['row_code'], 'column_code': item['column_code'],
            'field_label': item['field_label'],
            'current_value': item['current_value'],
            'expected_value': item['expected_value'],
            'unit': item['unit'], 'source_text': item['source_text'],
            'category': 'pending_confirm',
        } for item in items],
    }
    response = client.post('/api/report-warnings/import', json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _warnings(client):
    response = client.get('/api/report-warnings', params={'anchor_key': ANCHOR}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['items']


def _fill(client, **params):
    query = {'anchor_key': ANCHOR, **params}
    response = client.get('/api/report-fill-list', params=query, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _fill_row(result, line_code, column):
    return next(row for row in result['rows']
                if row['line_code'] == line_code and row['column'] == column)


class TestNineWarningsWorkbench:
    def test_translate_import_decide_draft_and_trace_share_ids(self, client):
        before = _report(client)['prepared_fingerprint']
        translated = _translate(client)
        assert translated['summary'] == {'parsed': 9, 'matched': 9,
                                         'unmatched': 0, 'headers': 1}
        imported = _import(client, translated['items'])
        assert len(imported['created']) == 9
        assert imported['duplicates'] == []
        assert imported['invalid'] == []

        warnings = _warnings(client)
        assert len(warnings) == 9
        first = next(item for item in warnings if item['row_code'] == 'IS-1')
        assert first['decision'] is None
        assert first['decision_revision'] == 0
        assert first['category'] == 'pending_confirm'
        assert first['suggested_category'] == 'verify'

        decision = client.post(f"/api/report-warnings/{first['id']}/decision", json={
            'warning_id': first['id'], 'expected_revision': 0,
            'expected_fingerprint': first['fingerprint'],
            'decision': 'verify', 'reason': '累计衔接需核对上期来源',
            'rule_ids': ['RULE-IS-001'],
        }, headers=HEADERS)
        assert decision.status_code == 200, decision.text
        assert decision.json()['warning']['category'] == 'verify'
        assert decision.json()['warning']['decision_revision'] == 1

        preview = client.post('/api/report-explanations/draft', json={
            'warning_id': first['id'], 'extra_note': '外面上期累计只含第一季度',
        }, headers=HEADERS)
        assert preview.status_code == 200, preview.text
        draft_body = preview.json()
        assert draft_body['target_key'] == 'income_statement:IS-1'
        assert '34011.03' in draft_body['body_plain']
        assert '9252.61' in draft_body['body_plain']
        assert '不在系统中修改本期发生额' in draft_body['body_plain']
        assert '规则待补充' in draft_body['body_plain']
        assert 'RULE-IS-001' not in draft_body['body_plain']

        draft = client.post('/api/report-explanations', json={
            'target_key': draft_body['target_key'], 'title': draft_body['title'],
            'body_markdown': draft_body['body_markdown'],
            'body_plain': draft_body['body_plain'],
            'warning_id': first['id'], 'rule_ids': draft_body['rule_ids'],
            'source_refs': draft_body['source_refs'],
        }, headers=HEADERS)
        assert draft.status_code == 200, draft.text
        confirmed = client.post(f"/api/report-explanations/{draft.json()['id']}/confirm", json={
            'explanation_id': draft.json()['id'], 'expected_revision': 1,
        }, headers=HEADERS)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['status'] == 'confirmed'

        trace = client.get('/api/report-trace', params={
            'anchor_key': ANCHOR, 'statement': 'income_statement',
            'line': 'IS-1', 'column': 'cumulative_amount',
        }, headers=HEADERS)
        assert trace.status_code == 200, trace.text
        trace_data = trace.json()
        assert trace_data['warnings'][0]['id'] == first['id']
        assert trace_data['warnings'][0]['decision_revision'] == 1
        assert trace_data['explanation_drafts'][0]['id'] == draft.json()['id']
        assert trace_data['rules'][0]['id'] == 'RULE-PENDING'
        assert trace_data['rules'][0]['title'] == '规则待补充'

        fill = _fill(client, compare_version_id=0)
        row = _fill_row(fill, 'IS-1', 'cumulative_amount')
        assert row['has_warning'] is True
        assert first['id'] in row['warning_ids']
        assert '警告：' in row['reason']
        assert fill['counts']['warnings'] == 9
        assert _report(client)['prepared_fingerprint'] == before


class TestTranslatePreview:
    def test_unmatched_lines_are_returned_not_written(self, client):
        translated = _translate(client, WARNING_TEXT + '\n不存在的项目\t1.00\t2.00\t3.00\t不相等')
        assert translated['summary']['matched'] == 9
        assert len(translated['unmatched']) == 1
        assert translated['unmatched'][0]['reason'] == '找不到对应报表行'
        assert _warnings(client) == []


class TestNoExplanationFieldScenario:
    def test_draft_with_evidence_keeps_unresolved_difference(self, client):
        before = _report(client)['prepared_fingerprint']
        translated = _translate(client, '营业收入\t34011.03\t2123.89\t7128.72\t不相等')
        imported = _import(client, translated['items'])
        warning_id = imported['created'][0]
        warning = next(item for item in _warnings(client) if item['id'] == warning_id)

        # 24,758.42 是外部大额差异，按 #30 的 0.01 策略只能标 must_fix；
        # 无说明栏场景仍可在系统内保存说明草稿，但不把差异伪装成可解释。
        decision = client.post(f'/api/report-warnings/{warning_id}/decision', json={
            'warning_id': warning_id, 'expected_revision': 0,
            'expected_fingerprint': warning['fingerprint'],
            'decision': 'must_fix', 'reason': '页面无说明栏，先记录差异待核对',
        }, headers=HEADERS)
        assert decision.status_code == 200, decision.text

        preview = client.post('/api/report-explanations/draft', json={
            'warning_id': warning_id, 'extra_note': '历史累计只含第一季度，本期不改账',
        }, headers=HEADERS).json()
        draft = client.post('/api/report-explanations', json={
            'target_key': preview['target_key'], 'title': preview['title'],
            'body_markdown': preview['body_markdown'], 'body_plain': preview['body_plain'],
            'warning_id': warning_id, 'rule_ids': preview['rule_ids'],
            'source_refs': preview['source_refs'],
        }, headers=HEADERS)
        assert draft.status_code == 200, draft.text
        assert any(ref['source_type'] == 'user_statement'
                   for ref in draft.json()['source_links'])
        client.post(f"/api/report-explanations/{draft.json()['id']}/confirm", json={
            'explanation_id': draft.json()['id'], 'expected_revision': 1,
        }, headers=HEADERS)

        current = next(item for item in _warnings(client) if item['id'] == warning_id)
        assert current['status'] == 'decided'
        assert current['category'] == 'must_fix'
        fill = _fill(client, compare_version_id=0)
        row = _fill_row(fill, 'IS-1', 'cumulative_amount')
        assert row['has_warning'] is True
        assert '警告：' in row['reason']
        assert _report(client)['prepared_fingerprint'] == before


class TestBalancedButMisclassified:
    def test_warning_survives_when_totals_balance(self, client):
        expense = client.post('/api/expenses', json={
            "functional_category": '管理费用',
            'category': '房租', 'amount': '123.45', 'expense_date': '2026-07-10',
            'payment_method': 'company', 'payment_status': 'unpaid',
        }, headers=HEADERS)
        assert expense.status_code == 200, expense.text

        report = _report(client)
        assets = _line(report, 'balance_sheet', 30)['end_amount']
        claims = _line(report, 'balance_sheet', 53)['end_amount']
        assert Decimal(str(assets)) == Decimal(str(claims))
        issue_codes = {issue['code'] for issue in report['precheck']['issues']}
        assert 'balance_sheet_unbalanced' not in issue_codes

        warning = client.post('/api/report-warnings', json={
            'source': 'internal_check', 'report_type': 'quarterly',
            'period_start': '2026-07-01', 'period_end': '2026-09-30',
            'anchor_key': ANCHOR,
            'item': {
                'row_code': 'BS-4', 'column_code': 'end_amount',
                'field_label': '应收账款', 'current_value': '0.00',
                'expected_value': '0.00', 'unit': '元',
                'source_text': '应收分类待核实：应归入其他应收款',
                'category': 'pending_confirm',
            },
        }, headers=HEADERS)
        assert warning.status_code == 200, warning.text

        listed = next(item for item in _warnings(client) if item['row_code'] == 'BS-4')
        assert listed['category'] == 'pending_confirm'
        assert listed['status'] == 'open'
        fill = _fill(client, compare_version_id=0)
        row = _fill_row(fill, 'BS-4', 'end_amount')
        assert row['has_warning'] is True
        assert '警告：' in row['reason']


class TestVersionCompare:
    def test_fill_list_compares_with_saved_version(self, client):
        report = _report(client)
        saved = client.post('/api/report-versions', json={
            'report_type': 'quarterly', 'date': '2026-09-30',
            'basis_note': '照填清单对照版本', 'expected_fingerprint': report['prepared_fingerprint'],
        }, headers=HEADERS)
        assert saved.status_code == 200, saved.text

        expense = client.post('/api/expenses', json={
            "functional_category": '管理费用',
            'category': '办公用品', 'amount': '88.00', 'expense_date': '2026-08-10',
            'payment_method': 'company', 'payment_status': 'unpaid',
        }, headers=HEADERS)
        assert expense.status_code == 200, expense.text

        fill = _fill(client)
        assert fill['compare_version_id'] == saved.json()['id']
        row = _fill_row(fill, 'IS-14', 'period_amount')
        assert row['old_value'] == '0.00'
        assert row['suggested_value'] == '88.00'
        assert row['changed'] is True
        assert '较版本' in row['reason']

        no_compare = _fill(client, compare_version_id=0)
        assert no_compare['compare_version_id'] is None
        assert _fill_row(no_compare, 'IS-14', 'period_amount')['old_value'] is None


class TestAssistantFillList:
    def test_assistant_reads_same_fill_list_and_rejects_other_account(self, client):
        from mcp_server import tools
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account({'account_id': get_account_id(),
                                   'instance_id': identity['instance_id']})
        result = tools.TOOL_HANDLERS['get_report_fill_list']({
            'anchor_key': ANCHOR, 'compare_version_id': 0,
        })
        api = client.get('/api/report-fill-list', params={
            'anchor_key': ANCHOR, 'compare_version_id': 0,
        }, headers=HEADERS)
        assert api.status_code == 200, api.text
        assert result['rows'] == api.json()['rows']
        assert result['counts'] == api.json()['counts']
        assert result['anchor_key'] == ANCHOR

        with pytest.raises(BusinessError) as failure:
            tools.TOOL_HANDLERS['get_report_fill_list']({
                'anchor_key': ANCHOR, 'account_id': 999999,
            })
        assert failure.value.code == ErrorCode.ACCOUNT_MISMATCH
