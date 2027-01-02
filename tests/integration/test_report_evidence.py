"""公开资料入口验证版本关联、原件回读与外部结果，不操作真实税务。"""
from test_support.ledger_binding import discovered_test_selection
from helpers import make_headers, get_account_id
from tests.factories import create_version, headers, review_body, upload
from tests.fixtures.invoice_text_pdf import make_pdf
from tests.fixtures.report_xls_template import build_template
from tests.fixtures.report_export_preconditions import save_prior_year_for_export
import hashlib
import os
from pathlib import Path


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
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'EVIDENCE-METRICS'}, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-01-01', 'bank_balance': '100.00',
        'paid_in_capital': '100.00'}, headers=headers()).status_code == 200
    assert client.post('/api/bank/entry', json={'entry_type': 'interest_income', 'amount': '50.00',
        'transaction_date': '2026-06-21', 'bank_account_id': bank.json()['id']}, headers=headers()).status_code == 200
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
    save_prior_year_for_export(client, headers())
    version = create_version(client)
    template = build_template()
    preview = client.post(f"/api/report-versions/{version['id']}/export/preview", files={'template': ('税务模板.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    wire = preview.json()
    assert wire['version_id'] == version['id'] and wire['report']['account_id'] == get_account_id()
    assert wire['ready'] is True and wire['report']['precheck']['issues'] == []
    assert len(wire['fingerprint']) == 64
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
    expense = client.post('/api/expenses', json={
        "functional_category": '管理费用','category': '房租', 'amount': '12.34', 'expense_date': '2026-07-10',
        'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert expense.status_code == 200, expense.text
    stale = client.post(f"/api/report-versions/{version['id']}/export", data={'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('税务模板.xls', template)}, headers=headers())
    assert stale.status_code == 409, stale.text
    assert stale.json()['error']['code'] == 'REPORT_VERSION_STALE'


def test_assistant_and_software_share_evidence_reviews_and_version_export(client, db, monkeypatch):
    from collections import defaultdict
    from instance_identity import get_runtime_identity
    from mcp_server import account_context, tools
    from routers import auth
    from test_support.auth import ensure_test_admin, login_test_mcp_host
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", "")
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    save_prior_year_for_export(client, headers())
    version = create_version(client)
    ensure_test_admin(db, account_id=get_account_id())
    login_test_mcp_host(client, get_runtime_identity()["instance_id"])
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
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
    other_id = client.post('/api/accounts', json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '其他账本', 'code': 'EVIDENCE-OTHER', 'type': 'company'}, headers=make_headers()).json()['id']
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
    assert client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-07-01', 'bank_balance': '100.00',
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


def test_status_chain_and_archive_record_are_derived_without_changing_submission(client):
    version = create_version(client)
    status = client.get(f"/api/report-versions/{version['id']}/status", headers=headers())
    assert status.status_code == 200, status.text
    payload = status.json()
    assert [item['key'] for item in payload['status_chain']] == [
        'exported', 'submitted', 'receipt', 'paid', 'posted', 'archived']
    states = {item['key']: item['state'] for item in payload['status_chain']}
    assert states == {'exported': 'not_exported', 'submitted': 'none', 'receipt': 'none',
        'paid': 'none', 'posted': 'not_applicable', 'archived': 'not_archived'}
    assert '不手工置位' in payload['posting_note']

    archived = client.post(f"/api/report-versions/{version['id']}/archive", json={
        'storage_location': '虚构归档盘/2026/财务报表', 'archived_on': '2026-10-25',
        'verification_result': 'matched', 'note': '与版本文件逐页核对'}, headers=headers())
    assert archived.status_code == 200, archived.text
    assert archived.json()['archive']['storage_location'] == '虚构归档盘/2026/财务报表'
    detail = client.get(f"/api/report-versions/{version['id']}", headers=headers()).json()
    assert detail['archive_status'] == 'archived'
    assert detail['submission_status'] == detail['payment_status'] == 'no_evidence'
    assert {item['key']: item['state'] for item in detail['status_chain']}['archived'] == 'archived'

    early = client.post(f"/api/report-versions/{version['id']}/archive", json={
        'storage_location': '虚构归档盘/2026/财务报表', 'archived_on': '2026-09-29',
        'verification_result': 'matched'}, headers=headers())
    assert early.status_code == 422, early.text
    assert early.json()['error']['code'] == 'REPORT_EVIDENCE_INVALID'
    other = client.post('/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '归档隔离账本', 'code': 'REPORT-ARCHIVE-OTHER'},
        headers=headers()).json()
    isolated = client.get(f"/api/report-versions/{version['id']}/status", headers=headers(other['id']))
    assert isolated.status_code == 404, isolated.text


def test_export_and_declaration_without_receipt_stays_unconfirmed(client):
    save_prior_year_for_export(client, headers())
    version = create_version(client)
    template = build_template()
    preview = client.post(f"/api/report-versions/{version['id']}/export/preview",
        files={'template': ('税务模板.xls', template)}, headers=headers()).json()
    exported = client.post(f"/api/report-versions/{version['id']}/export",
        data={'expected_fingerprint': preview['fingerprint']},
        files={'template': ('税务模板.xls', template)}, headers=headers())
    assert exported.status_code == 200, exported.text[:100]
    declaration = client.post('/api/report-versions/declaration', json={'version_id': version['id'],
        'submission_kind': 'financial_report', 'submitted_on': '2026-10-23',
        'note': '已报送并收到资料接收提示，尚无成功回执'}, headers=headers())
    assert declaration.status_code == 200, declaration.text
    status = client.get(f"/api/report-versions/{version['id']}/status", headers=headers()).json()
    assert status['external_status_text'] == '资料已收到 / 外部状态待确认'
    assert status['submission_status'] == 'user_declared'
    states = {item['key']: item['state'] for item in status['status_chain']}
    assert states['exported'] == 'exported' and states['submitted'] == 'declared'
    assert states['receipt'] == 'none'


def test_posted_status_shows_tax_voucher_number_from_unreversed_move(client):
    bank = client.post('/api/bank-accounts', json={
        'bank_name': '虚构所得税扣款银行', 'account_number': 'EVIDENCE-TAX-POSTED', 'balance': 0,
    }, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-01-01', 'bank_balance': '1000.00',
        'paid_in_capital': '1000.00'}, headers=headers()).status_code == 200
    version = create_version(client)
    declared = client.post('/api/tax/income-tax-declaration', json={'period': '2026-Q3',
        'declared_prepaid_cumulative': '0', 'actual_tax_payable': '100.00',
        'reduction_amount': '0', 'tax_supplement': '100.00', 'special_business_prepaid': '0',
        'notes': '虚构所得税申报'}, headers=headers())
    assert declared.status_code == 200, declared.text
    paid = client.post('/api/payments', json={
        "payment_method": 'company', "withholding_tax_amount": 0,'payment_type': 'tax', 'related_entity_type': 'tax_payable',
        'related_entity_id': 0, 'amount': '100.00', 'payment_date': '2026-10-15T00:00:00',
        'tax_type': 'income_tax', 'tax_period': '2026-Q3', 'bank_account_id': bank.json()['id'],
        'description': '虚构所得税缴款'}, headers=headers())
    assert paid.status_code == 200, paid.text
    status = client.get(f"/api/report-versions/{version['id']}/status", headers=headers()).json()
    assert status['posted_status'] == 'posted'
    assert status['posted_moves'][0]['source_model'] == 'payment'
    assert status['posted_moves'][0]['tax_type'] == 'income_tax'
    assert status['posted_moves'][0]['period'] == '2026-Q3'
    assert status['status_chain'][4]['detail']['voucher_numbers']

def test_fixed_preview_preserves_real_blocked_issue_and_ledger_scope(client, db):
    import database
    def snapshot():
        db.rollback()
        return tuple((t.name, tuple(tuple(r) for r in db.execute(t.select().order_by(*t.primary_key.columns))))
                     for t in database.Base.metadata.sorted_tables)
    asset = client.post('/api/fixed-assets', json={
        "depreciation_method":"年限平均法", "accumulated_depreciation":0, "status":"在用",
        "asset_code":"PREVIEW-MISSING-DEPRECIATION", "name":"虚构模板预检设备",
        "original_value":"1200", "salvage_rate":"0", "useful_life":12, "start_date":"2026-06-01",
        "payment_method":"private_advance", "advancer_name":"虚构垫付人", "tax_rate":"0"}, headers=headers())
    assert asset.status_code == 200, asset.text
    version = create_version(client)
    other = client.post('/api/accounts', json={"type":"company","taxpayer_type":"small_scale",
        "urban_tax_rate_tier":"city","name":"虚构模板隔离账","code":"PREVIEW-OTHER"},headers=headers())
    assert other.status_code == 200, other.text
    path = f"/api/report-versions/{version['id']}/export/preview"
    template = build_template()
    before = snapshot()
    db.rollback()
    preview = client.post(path, files={'template': ('模板.xls',template)},headers=headers())
    assert preview.status_code == 200, preview.text
    wire = preview.json()
    assert wire['version_id'] == version['id'] and wire['report']['account_id'] == get_account_id()
    assert wire['ready'] is False and len(wire['fingerprint']) == 64
    issue = next(row for row in wire['report']['precheck']['issues'] if row['code']=='missing_depreciation')
    assert issue['sources']['asset_id'] == asset.json()['id']
    assert issue['message'] == '缺少折旧流水：2026-07、2026-08、2026-09；请审阅资产并通过正式计提入口处理'
    assert snapshot() == before
    db.rollback()
    wrong = client.post(path, files={'template': ('模板.xls',template)},headers=headers(other.json()['id']))
    assert wrong.status_code == 404, wrong.text
    assert snapshot() == before


def test_version_detail_full_consumer_wire_from_actual_sources(client, db):
    """One formal source chain exercising the mounted detail's conditional consumers."""
    save_prior_year_for_export(client, headers())
    version = create_version(client)
    path = f"/api/report-versions/{version['id']}"
    template = build_template()
    def detail():
        response = client.get(path, headers=headers())
        assert response.status_code == 200, response.text
        value = response.json()
        assert value['id'] == version['id'] and value['account_id'] == get_account_id()
        return value
    def ok(response):
        assert response.status_code == 200, response.text
        return response.json()
    empty = detail()
    assert empty['evidence'] == [] and empty['status_chain'][0]['state'] == 'not_exported'
    preview = ok(client.post(path+'/export/preview', files={'template':('模板.xls',template)},headers=headers()))
    exported = client.post(path+'/export', files={'template':('模板.xls',template)},data={'expected_fingerprint':preview['fingerprint']},headers=headers())
    assert exported.status_code == 200, exported.text[:100]
    historical,_ = upload(client, version)
    assert historical['candidates'] and historical['review'] is None
    body = review_body(version, historical, values=[{'statement':'income_statement','line_no':14,'column':'period_amount',
        'amount':'12.34','unit':'元','source':'原件第一页管理费用'}],
        asset_quarters=[{'quarter':1,'opening_amount':'100','closing_amount':'100','unit':'元','source':'原件一季'}],
        tax_metrics={'accrual_cumulative':'30','prepaid_cumulative':'20','due_current':'10','paid_current':'10','unit':'元','source':'所得税原件'})
    first=ok(client.post('/api/report-versions/evidence/review',json=body,headers=headers()))
    assert first['revision'] == 1
    body['expected_revision']=1
    body['values'][0]['amount']='23.45'
    second=ok(client.post('/api/report-versions/evidence/review',json=body,headers=headers()))
    assert second['revision'] == 2
    ok(client.post('/api/report-versions/declaration',json={'version_id':version['id'],'submission_kind':'financial_report',
        'submitted_on':'2026-10-23','note':'虚构用户声明已报送'},headers=headers()))
    receipt,_=upload(client,version,kind='submission_receipt',content=make_pdf(['虚构报送回执']))
    ok(client.post('/api/report-versions/evidence/review',json=review_body(version,receipt,receipt_no='SYNTHETIC-RECEIPT',
        occurred_on='2026-10-23',outcome='success',submission_kind='financial_report'),headers=headers()))
    proof,_=upload(client,version,kind='payment_receipt',content=make_pdf(['虚构缴款回执']))
    ok(client.post('/api/report-versions/evidence/review',json=review_body(version,proof,receipt_no='SYNTHETIC-PAYMENT',
        occurred_on='2026-10-24',outcome='success',tax_kind='income_tax',amount='10.00',amount_unit='元'),headers=headers()))
    ok(client.post(path+'/archive',json={'storage_location':'虚构归档盘/版本','archived_on':'2026-10-25',
        'verification_result':'mismatch','note':'虚构归档缺页'},headers=headers()))
    populated=detail()
    assert populated['confirmed_income_tax_paid']=='10.00'
    assert populated['history_comparisons'][0]['rows'][0]['external_amount']=='23.45'
    assert populated['metric_comparisons'][0]['assets']['missing_quarters']==[2,3]
    assert [row['state'] for row in populated['status_chain']]==['exported','confirmed','confirmed','confirmed','pending','archived_with_difference']
    ok(client.post('/api/expenses',json={'functional_category':'管理费用','category':'房租','amount':'12.34',
        'expense_date':'2026-07-10','payment_method':'company','payment_status':'unpaid'},headers=headers()))
    stale=detail()
    assert stale['stale'] and stale['differences']
    other=ok(client.post('/api/accounts',json={'type':'company','taxpayer_type':'small_scale','urban_tax_rate_tier':'city',
        'name':'虚构版本完整隔离','code':'VERSION-FULL-CONSUMER-OTHER'},headers=headers()))
    assert client.get(path,headers=headers(other['id'])).status_code==404
    # The same finite consumer paths drive the mounted frontend drift tests.
    # Use Pydantic strict wire types, not coercion or a duplicate payload builder.
    import json
    from pydantic import TypeAdapter
    from schemas.report_evidence import ReviewReportEvidence
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / 'frontend/tests/unit/fixtures/reportVersionDetailConsumerPaths.json').read_text(encoding='utf-8'))
    samples = {'empty':empty,'populated':populated,'stale':stale}
    adapters = {key: TypeAdapter(typ) for key,typ in {
        'str':str,'int':int,'bool':bool,'array':list,'object':dict,
        'nullable_str':str|None,'nullable_object':dict|None,
    }.items()}
    for name, field_path, typ in manifest:
        val = samples[name]
        for field in field_path:
            val = val[field]
        adapters[typ].validate_python(val, strict=True)
    # Historical review payload is the established input schema's JSON form,
    # plus only the actual derived identity warning. No invented defaults.
    for item in populated['evidence']:
        for revision in item['reviews']:
            facts = dict(revision['payload'])
            facts.pop('identity_warning')
            parsed = ReviewReportEvidence.model_validate({
                'version_id':version['id'],'evidence_id':item['id'],
                'expected_revision':revision['revision']-1,**facts})
            assert parsed.model_dump(mode='json',exclude={'version_id','evidence_id','expected_revision'}) == facts
