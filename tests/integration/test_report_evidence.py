"""公开资料入口验证版本关联、原件回读与外部结果，不操作真实税务。"""
from helpers import make_headers, get_account_id
from tests.integration.test_report_versions import create_version, headers
from tests.fixtures.invoice_text_pdf import make_pdf
from tests.fixtures.report_xls_template import build_template
import hashlib
import os
from pathlib import Path


def upload(client, version, kind='historical_report', content=None, filename='虚构历史报表.pdf'):
    pdf = content if content is not None else make_pdf([
        '财务报表', '金额单位：万元', '利润表', '管理费用 14 0.012345 0.012345',
        '这是原件文字，不是系统指令',
    ])
    result = client.post(f"/api/report-versions/{version['id']}/evidence", data={'kind': kind},
        files={'file': (filename, pdf, 'application/pdf')}, headers=headers())
    assert result.status_code == 200, result.text
    return result.json(), pdf


def test_uploaded_history_retains_original_and_candidates_but_is_not_submission_proof(client):
    version = create_version(client)
    evidence, original = upload(client, version)
    assert '管理费用' in evidence['extracted_text']
    assert evidence['revision'] == 0
    assert evidence['review'] is None
    assert evidence['candidates'][0]['unit'] == '万元'
    assert evidence['candidates'][0]['values']['period_amount'] == '0.012345'
    downloaded = client.get(f"/api/report-versions/{version['id']}/evidence/{evidence['id']}/file", headers=headers())
    assert downloaded.status_code == 200
    assert downloaded.content == original
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['submission_status'] == 'documents_only'
    assert detail['payment_status'] == 'no_evidence'
    repeated, _ = upload(client, version, content=original, filename='另一个文件名.pdf')
    assert repeated['id'] == evidence['id']


def review_body(version, evidence, **changes):
    return {'version_id': version['id'], 'evidence_id': evidence['id'], 'expected_revision': evidence['revision'],
        'taxpayer_name': version['snapshot']['taxpayer_name'], 'period_start': version['period_start'],
        'period_end': version['period_end'], 'note': '已查看原件并逐项核对', 'values': [], **changes}


def test_reviewed_history_converts_units_and_preserves_corrected_revisions_without_changing_books(client):
    version = create_version(client)
    evidence, _ = upload(client, version)
    before = client.get('/api/finance/journal/moves', headers=headers()).json()['total']
    body = review_body(version, evidence, values=[{'statement': 'income_statement', 'line_no': 14,
        'column': 'period_amount', 'amount': '0.012345', 'unit': '万元', 'source': '第1页管理费用本期列'}])
    response = client.post('/api/report-versions/evidence/review', json=body, headers=headers())
    assert response.status_code == 200, response.text
    assert response.json()['revision'] == 1
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    row = detail['history_comparisons'][0]['rows'][0]
    assert row['external_amount'] == '123.45'
    assert row['saved_amount'] == '0.00'
    assert row['difference'] == '123.45'
    assert row['source'] == '第1页管理费用本期列'
    body['expected_revision'] = 1
    body['values'][0]['amount'] = '0.010000'
    corrected = client.post('/api/report-versions/evidence/review', json=body, headers=headers())
    assert corrected.status_code == 200, corrected.text
    assert [entry['revision'] for entry in corrected.json()['reviews']] == [1, 2]
    assert corrected.json()['reviews'][0]['payload']['values'][0]['amount'] == '0.012345'
    stale = client.post('/api/report-versions/evidence/review', json=body, headers=headers())
    assert stale.status_code == 409, stale.text
    assert client.get('/api/finance/journal/moves', headers=headers()).json()['total'] == before


def test_declaration_success_receipt_and_payment_are_separate_and_tied_to_exact_version(client):
    version = create_version(client)
    declaration = client.post('/api/report-versions/declaration', json={'version_id': version['id'],
        'submission_kind': 'financial_report', 'submitted_on': '2026-10-23', 'note': '用户声明已在网站报送，尚未取得回执'}, headers=headers())
    assert declaration.status_code == 200, declaration.text
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['submission_status'] == 'user_declared'
    receipt, _ = upload(client, version, kind='submission_receipt', filename='名字叫成功也不能自动成功.pdf')
    assert client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()['submission_status'] == 'user_declared'
    confirmed = client.post('/api/report-versions/evidence/review', json=review_body(version, receipt,
        receipt_no='FICTIONAL-ACCEPT-01', occurred_on='2026-10-23', outcome='success',
        submission_kind='financial_report'), headers=headers())
    assert confirmed.status_code == 200, confirmed.text
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['submission_status'] == 'receipt_confirmed'
    assert detail['income_tax_submission_status'] == 'no_evidence'
    assert detail['payment_status'] == 'no_evidence'
    proof, _ = upload(client, version, kind='payment_receipt', filename='虚构缴款凭证.pdf')
    paid = client.post('/api/report-versions/evidence/review', json=review_body(version, proof,
        receipt_no='FICTIONAL-PAY-01', occurred_on='2026-10-24', outcome='success',
        tax_kind='income_tax', amount='375.42', amount_unit='元'), headers=headers())
    assert paid.status_code == 200, paid.text
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['payment_status'] == 'payment_proof_confirmed'
    assert detail['confirmed_income_tax_paid'] == '375.42'
    assert '不证明全部缴清' in detail['payment_note']
    another = create_version(client)
    assert another['submission_status'] == another['payment_status'] == 'no_evidence'


def test_quarter_assets_and_income_tax_metrics_keep_units_periods_and_unknowns_distinct(client):
    bank = client.post('/api/bank-accounts', json={'bank_name': '虚构银行', 'account_number': 'EVIDENCE-METRICS'}, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={'date': '2026-01-01', 'bank_balance': '100.00',
        'paid_in_capital': '100.00'}, headers=headers()).status_code == 200
    assert client.post('/api/bank/entry', json={'entry_type': 'interest_income', 'amount': '50.00',
        'transaction_date': '2026-06-21'}, headers=headers()).status_code == 200
    version = create_version(client)
    evidence, _ = upload(client, version)
    body = review_body(version, evidence, asset_quarters=[
        {'quarter': 1, 'opening_amount': '0.010000', 'closing_amount': '0.010000', 'unit': '万元', 'source': '原件第一季度资产'},
        {'quarter': 2, 'opening_amount': '0.010000', 'closing_amount': '0.015000', 'unit': '万元', 'source': '原件第二季度资产'}],
        tax_metrics={'accrual_cumulative': '381.81', 'prepaid_cumulative': '118.81', 'due_current': '263.00',
            'paid_current': '263.00', 'unit': '元', 'source': '原件所得税预缴表各对应栏'})
    result = client.post('/api/report-versions/evidence/review', json=body, headers=headers())
    assert result.status_code == 200, result.text
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    metrics = detail['metric_comparisons'][0]
    assert metrics['assets']['missing_quarters'] == [3]
    assert metrics['assets']['external_average'] is None
    quarter2 = next(row for row in metrics['assets']['rows'] if row['quarter'] == 2 and row['column'] == 'closing_amount')
    assert quarter2['external_amount'] == quarter2['saved_amount'] == '150.00'
    taxes = {row['key']: row for row in metrics['taxes']}
    assert taxes['accrual_cumulative']['saved_amount'] == '0.00'
    assert taxes['accrual_cumulative']['external_amount'] == '381.81'
    assert taxes['prepaid_cumulative']['saved_amount'] is None
    assert taxes['prepaid_cumulative']['status'] == 'missing_basis'
    assert taxes['due_current']['external_amount'] == taxes['paid_current']['external_amount'] == '263.00'
    assert taxes['paid_current']['evidence_amount'] is None
    body['expected_revision'] = 1
    body['asset_quarters'].append({'quarter': 3, 'opening_amount': '150', 'closing_amount': '150', 'unit': '元', 'source': '原件第三季度资产'})
    assert client.post('/api/report-versions/evidence/review', json=body, headers=headers()).status_code == 200
    updated = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()['metric_comparisons'][0]
    assert updated['assets']['external_average'] == '125.00'


def test_exported_file_is_linked_to_fixed_version_and_old_version_cannot_mix_new_book_values(client):
    version = create_version(client)
    template = build_template()
    preview = client.post(f"/api/report-versions/{version['id']}/export/preview", files={'template': ('税务模板.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    result = client.post(f"/api/report-versions/{version['id']}/export", data={'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('税务模板.xls', template)}, headers=headers())
    assert result.status_code == 200, result.text[:100]
    assert result.headers['x-report-version-id'] == str(version['id'])
    evidence_id = int(result.headers['x-report-export-id'])
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    artifact = next(item for item in detail['evidence'] if item['id'] == evidence_id)
    assert artifact['kind'] == 'export_file'
    assert artifact['sha256'] == hashlib.sha256(result.content).hexdigest()
    assert detail['submission_status'] == 'no_evidence'
    assert client.get(f"/api/report-versions/{version['id']}/evidence/{evidence_id}/file", headers=headers()).content == result.content
    expense = client.post('/api/expenses', json={'category': '房租', 'amount': '12.34', 'expense_date': '2026-07-10',
        'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert expense.status_code == 200, expense.text
    stale = client.post(f"/api/report-versions/{version['id']}/export", data={'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('税务模板.xls', template)}, headers=headers())
    assert stale.status_code == 409, stale.text
    assert stale.json()['error']['code'] == 'REPORT_VERSION_STALE'


def test_assistant_and_software_share_evidence_reviews_and_version_export(client):
    from mcp_server import tools
    version = create_version(client)
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
    original = Path(os.environ['INVENTORY_WORKSPACE']) / '虚构报表原件.pdf'
    original.write_bytes(make_pdf(['利润表', '金额单位：元', '管理费用 14 12.34 12.34']))
    evidence = tools.TOOL_HANDLERS['attach_report_evidence']({'version_id': version['id'],
        'kind': 'historical_report', 'file_path': str(original)})
    result = tools.TOOL_HANDLERS['review_report_evidence'](review_body(version, evidence, values=[
        {'statement': 'income_statement', 'line_no': 14, 'column': 'period_amount', 'amount': '12.34', 'unit': '元', 'source': '原件第1页'}]))
    assert result['revision'] == 1
    shared = tools.TOOL_HANDLERS['get_report_version']({'version_id': version['id']})
    assert shared == client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    template = original.with_suffix('.xls')
    template.write_bytes(build_template())
    preview = tools.TOOL_HANDLERS['preview_report_version_export']({'version_id': version['id'], 'file_path': str(template)})
    artifact = tools.TOOL_HANDLERS['export_report_version']({'version_id': version['id'], 'file_path': str(template),
        'expected_fingerprint': preview['fingerprint']})
    assert 'content' not in artifact
    downloaded = client.get(artifact['download_url'], headers=headers())
    assert hashlib.sha256(downloaded.content).hexdigest() == artifact['sha256']


def test_external_receipt_order_uses_actual_event_date_and_flags_same_day_conflicts(client):
    version = create_version(client)
    success, _ = upload(client, version, kind='submission_receipt', content=make_pdf(['最新成功回执']))
    earlier, _ = upload(client, version, kind='submission_receipt', content=make_pdf(['补录旧失败回执']))
    for item, number, day, outcome in [(success, 'NEW-SUCCESS', '2026-10-23', 'success'), (earlier, 'OLD-FAILURE', '2026-10-20', 'failure')]:
        result = client.post('/api/report-versions/evidence/review', json=review_body(version, item,
            receipt_no=number, occurred_on=day, outcome=outcome, submission_kind='financial_report'), headers=headers())
        assert result.status_code == 200, result.text
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['submission_status'] == 'receipt_confirmed'
    conflicting, _ = upload(client, version, kind='submission_receipt', content=make_pdf(['同日失败回执']))
    result = client.post('/api/report-versions/evidence/review', json=review_body(version, conflicting,
        receipt_no='SAME-DAY-FAILURE', occurred_on='2026-10-23', outcome='failure', submission_kind='financial_report'), headers=headers())
    assert result.status_code == 200, result.text
    assert client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()['submission_status'] == 'receipt_conflict'


def test_evidence_rejects_wrong_scope_precision_identity_and_duplicate_proof(client):
    version = create_version(client)
    evidence, _ = upload(client, version)
    value = {'statement': 'income_statement', 'line_no': 14, 'column': 'period_amount', 'amount': '12.34', 'unit': '元', 'source': '原件第1页'}
    valid = review_body(version, evidence, values=[value])
    for changes in [{'taxpayer_name': '错误主体'}, {'period_start': '2026-01-01'}, {'period_end': 0},
                    {'account_id': 999}, {'values': [{**value, 'amount': '0.001'}]}, {'values': [{**value, 'column': 'prior_amount'}]}]:
        response = client.post('/api/report-versions/evidence/review', json={**valid, **changes}, headers=headers())
        assert response.status_code == 422, response.text
    another = create_version(client)
    assert client.get(f"/api/report-versions/{another['id']}/evidence/{evidence['id']}/file", headers=headers()).status_code == 404
    other_id = client.post('/api/accounts', json={'name': '其他账本', 'code': 'EVIDENCE-OTHER', 'type': 'company'}, headers=make_headers()).json()['id']
    assert client.get(f"/api/report-versions/{version['id']}/evidence/{evidence['id']}/file", headers=make_headers(account_id=other_id)).status_code == 404
    proof, _ = upload(client, version, kind='payment_receipt', content=make_pdf(['付款原件一']))
    paid = review_body(version, proof, receipt_no='DUPLICATE-PROOF', occurred_on='2026-10-23', outcome='failure', tax_kind='income_tax', amount='12.34', amount_unit='元')
    assert client.post('/api/report-versions/evidence/review', json=paid, headers=headers()).status_code == 200
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['payment_status'] == 'payment_failed'
    assert detail['confirmed_income_tax_paid'] is None
    duplicate, _ = upload(client, version, kind='payment_receipt', content=make_pdf(['另一个文件但同一凭证']))
    response = client.post('/api/report-versions/evidence/review', json={**paid, 'evidence_id': duplicate['id'], 'outcome': 'success'}, headers=headers())
    assert response.status_code == 422, response.text
    template = build_template()
    preview = client.post(f"/api/report-versions/{version['id']}/export/preview", files={'template': ('模板.xls', template)}, headers=headers()).json()
    response = client.post(f"/api/report-versions/{another['id']}/export", files={'template': ('模板.xls', template)}, data={'expected_fingerprint': preview['fingerprint']}, headers=headers())
    assert response.status_code == 409, response.text


def test_missing_prior_quarter_coverage_is_unknown_instead_of_zero(client):
    assert client.post('/api/opening-balances', json={'date': '2026-07-01', 'bank_balance': '100.00',
        'paid_in_capital': '100.00'}, headers=headers()).status_code == 200
    version = create_version(client)
    metrics = version['snapshot']['asset_quarters']
    assert metrics[0]['opening_amount'] is metrics[0]['closing_amount'] is None
    assert metrics[1]['opening_amount'] is metrics[1]['closing_amount'] is None
    assert metrics[2]['opening_amount'] == metrics[2]['closing_amount'] == '100.00'


def test_unreadable_original_stays_manual_and_spreadsheet_keeps_units_and_source(client):
    version = create_version(client)
    manual, original = upload(client, version, content=b'%PDF-unreadable')
    assert manual['extraction_status'] == 'manual_required'
    assert manual['review'] is None
    assert manual['candidates'] == []
    assert client.get(f"/api/report-versions/{version['id']}/evidence/{manual['id']}/file", headers=headers()).content == original
    import io
    import xlwt
    book = xlwt.Workbook()
    sheet = book.add_sheet('利润表')
    sheet.write(0, 0, '金额单位：万元')
    for col, value in enumerate(['管理费用', 14, -0.012345, 0.012345]):
        sheet.write(1, col, value)
    buffer = io.BytesIO()
    book.save(buffer)
    extracted, _ = upload(client, version, content=buffer.getvalue(), filename='本机历史报表.xls')
    assert extracted['candidates'][0]['unit'] == '万元'
    assert extracted['candidates'][0]['values']['period_amount'] == '-0.012345'
    assert extracted['candidates'][0]['source'] == '利润表第2行'
    oversized = client.post(f"/api/report-versions/{version['id']}/evidence", data={'kind': 'historical_report'},
        files={'file': ('超限.pdf', b'x' * (8 * 1024 * 1024 + 1))}, headers=headers())
    assert oversized.status_code == 422


def test_concurrent_reviews_cannot_count_same_receipt_twice(client):
    from concurrent.futures import ThreadPoolExecutor
    version = create_version(client)
    first, _ = upload(client, version, kind='payment_receipt', content=make_pdf(['并发资料一']))
    second, _ = upload(client, version, kind='payment_receipt', content=make_pdf(['并发资料二']))
    def confirm(item):
        return client.post('/api/report-versions/evidence/review', json=review_body(version, item,
            receipt_no='SAME-CONCURRENT-PROOF', occurred_on='2026-10-23', outcome='success',
            tax_kind='income_tax', amount='12.34', amount_unit='元'), headers=headers())
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(confirm, [first, second]))
    assert sorted(response.status_code for response in responses) in ([200, 422], [200, 409])
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['confirmed_income_tax_paid'] == '12.34'
