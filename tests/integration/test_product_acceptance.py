"""产品A01—A14的完整虚构案例；仅从公开入口写入并核验财务结果。"""
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path

import xlrd
from test_support.ledger_binding import discovered_test_selection
from helpers import make_headers, get_account_id, get_entity_id
from factories import api_create_product, api_create_supplier, api_create_customer
from tests.fixtures.invoice_text_pdf import make_pdf
from tests.fixtures.report_xls_template import build_template
from tests.integration.test_report_evidence import upload as upload_evidence, review_body


def test_full_fictional_invoice_to_report_and_external_results(client, tmp_path):
    from mcp_server import tools
    h = make_headers(operator='user', account_id=get_account_id())
    evidence_dir = os.environ.get('INVENTORY_ACCEPTANCE_EVIDENCE')
    output = Path(evidence_dir).resolve() if evidence_dir else tmp_path
    assert not evidence_dir or (output.parent / '.inventory-test-workspace.json').is_file()
    output.mkdir(exist_ok=True)
    evidence = []
    def record(case, operation, expected, actual):
        evidence.append({'case': case, 'operation': operation, 'expected': expected, 'actual': actual, 'result': 'passed'})
        (output / 'acceptance-A01-A14.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    def request(method, path, **kwargs):
        response = client.request(method, path, headers=kwargs.pop('headers', h), **kwargs)
        assert response.status_code == 200, response.text
        return response.json()
    def report():
        return request('GET', '/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly', 'date': '2026-09-30'})
    def todos():
        return request('GET', '/api/business-todos', params={'as_of': '2026-10-24'})['items']
    def row(data, sheet, line):
        return next(value for value in data[sheet] if value['line_no'] == line)
    identity = client.get('/api/health').json()['identity']
    bad = client.post('/api/intakes/upload', headers={**h, 'X-Instance-ID': 'fictional-wrong-instance'},
        files={'file': ('错误实例.pdf', b'%PDF-fictional', 'application/pdf')})
    assert bad.status_code == 409, bad.text
    tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
    assert tools.get_connection_context({})['identity'] == identity
    record('A01', '比较网页与助手身份，并以错误实例标识上传', '错实例拒绝写入，助手与网页同一实例', {'wrong_status': bad.status_code, 'code': bad.json()['error']['code']})
    bank = request('POST', '/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构验收银行', 'account_number': 'FICTIONAL-ACCEPTANCE-BANK'})
    bank_id = get_entity_id(bank)
    request('POST', '/api/opening-balances', json={"cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'bank_balance': '1000', 'paid_in_capital': '1000'})
    supplier, _ = api_create_supplier(client, h, name='虚构完整案例供应商')
    customer, _ = api_create_customer(client, h, name='虚构完整案例客户')
    goods, _ = api_create_product(client, h, name='虚构转售设备')
    material, _ = api_create_product(client, h, name='虚构维修材料')
    service, _ = api_create_product(client, h, name='虚构维修服务', track_inventory=False)
    originals = []
    def intake(number, direction, amount, tax, issue_date, title):
        counterparty = '虚构完整案例供应商' if direction == 'in' else '虚构完整案例客户'
        pdf = make_pdf(['电子发票（增值税专用发票）', f'发票号码：{number}', '开票日期：' + issue_date.replace('-', '年', 1).replace('-', '月') + '日',
            '购买方名称：虚构验收公司', '销售方名称：' + counterparty,
            f'合计 ¥{Decimal(amount)-Decimal(tax):.2f} ¥{tax}', f'价税合计（小写）¥{amount}'])
        data = request('POST', '/api/intakes/upload', files={'file': (title, pdf, 'application/pdf')})
        assert data['extraction']['fields']['invoice_no']['value'] == number
        assert data['invoice_id'] is None
        originals.append((title, pdf, data['id']))
        (output / title).write_bytes(pdf)
        request('PATCH', f"/api/intakes/{data['id']}", json={
"certification_status": 'n_a', "is_red_invoice": False,'invoice_no': number, 'direction': direction,
            'invoice_type': 'special' if direction == 'in' else 'ordinary', 'counterparty_name': counterparty,
            'issue_date': issue_date, 'tax_rate': '0.13' if direction == 'in' else '0',
            'amount_with_tax': amount, 'tax_amount': tax})
        return data['id']
    def execute(intake_id, facts):
        base = f'/api/intakes/{intake_id}/business'
        revision = tools.TOOL_HANDLERS['get_intake_business']({'intake_id': intake_id})['revision']
        facts_result = tools.TOOL_HANDLERS['save_intake_business_facts']({'intake_id': intake_id, 'expected_revision': revision, 'changes': facts})
        assert facts_result['status'] == 'draft'
        assert request('GET', base)['facts'] == facts_result['facts']
        preview = tools.TOOL_HANDLERS['preview_intake_business']({'intake_id': intake_id})
        assert preview['status'] == 'previewed', preview
        executed = tools.TOOL_HANDLERS['execute_intake_business']({'intake_id': intake_id, 'preview_token': preview['preview_token']})
        assert executed['status'] == 'executed', executed
        assert request('GET', base)['result'] == executed['result']
        return executed['result']
    purchase = intake('99990000000000000101', 'in', '1130.00', '130.00', '2026-10-02', '虚构设备票.pdf')
    pending = request('GET', f'/api/intakes/{purchase}/business')
    assert 'actual_date' in pending['missing_fields']
    assert row(report(), 'balance_sheet', 9)['end_amount'] == 0
    record('A03', '上传10月票但未确认交付，读取三季度报表及事实缺口', '实际日期待确认，不按开票日期直接归入三季度', {'missing_fields': pending['missing_fields'], 'q3_inventory': 0})
    tools.TOOL_HANDLERS['save_intake_business_facts']({'intake_id': purchase, 'expected_revision': 0, 'changes': {'business_kind': 'purchase'}})
    failure = tools.TOOL_HANDLERS['preview_intake_business']({'intake_id': purchase})
    assert failure['status'] == 'failed' and failure['result'] is None
    assert next(task for task in todos() if task['key'] == f'intake:{purchase}')['status'] == 'execution_failed'
    record('A03', '保存不完整采购事实并预演', '事实保存为草稿，预演失败明确保留，不能显示已入账',
        {'saved_facts': failure.get('facts'), 'preview': failure, 'todo_status': 'execution_failed'})
    result = execute(purchase, {
'business_kind': 'purchase', 'purpose': 'resale', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier, 'amount_with_tax': '1130', 'tax_amount': '130',
        'input_tax_deducted': False, 'items': [{'product_id': goods, 'quantity': 1, 'unit_price': '1130', 'tax_rate': '0.13'}],
        'settlement': 'personal', 'settlement_date': '2026-09-28', 'settlement_amount': '1130', 'advancer_name': '虚构垫付人'})
    assert result['business_date'] == '2026-09-28' and result['invoice_date'] == '2026-10-02'
    assert row(report(), 'balance_sheet', 12)['end_amount'] == 1130
    assert all(line['credit'] == '0.00' for v in result['vouchers'] for line in v['lines'] if line['account_code'] == '1002')
    supplier_balance = request('GET', f'/api/finance/receivable/partner/{supplier}', params={'partner_type': 'supplier', 'as_of_date': '2026-09-30'})
    assert Decimal(str(supplier_balance['balance'])) == 0
    record('A04', '确认9月取得转售设备、10月交付客户前保留库存、个人垫付', '库存商品1130元；供应商往来清偿，形成个人往来，不动公司资金', result)
    mat = intake('99990000000000000102', 'in', '226.00', '26.00', '2026-09-20', '虚构材料票.pdf')
    material_result = execute(mat, {
'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-20',
        'delivery_completed': True, 'partner_id': supplier, 'amount_with_tax': '226', 'tax_amount': '26',
        'input_tax_deducted': False, 'items': [{'product_id': material, 'quantity': 2, 'unit_price': '113', 'tax_rate': '0.13'}],
        'settlement': 'personal', 'settlement_date': '2026-09-20', 'settlement_amount': '226', 'advancer_name': '虚构垫付人'})
    assert row(report(), 'balance_sheet', 10)['end_amount'] == 226
    assert row(report(), 'income_statement', 2)['period_amount'] == 0
    record('A05', '确认旧材料保留以后维修，个人垫付', '原材料226元，未耗用不转成本，保留垫付关联', material_result)
    sale = intake('99990000000000000103', 'out', '240.00', '0.00', '2026-08-20', '虚构维修票.pdf')
    sale_result = execute(sale, {'business_kind': 'sale', 'purpose': 'service', 'actual_date': '2026-08-20',
        'delivery_completed': True, 'partner_id': customer, 'amount_with_tax': '240', 'tax_amount': '0',
        'items': [{'product_id': service, 'quantity': 1, 'unit_price': '240', 'tax_rate': '0'}],
        'settlement': 'company', 'settlement_date': '2026-09-17', 'settlement_amount': '240', 'bank_account_id': bank_id})
    interest = request('POST', '/api/bank/entry', json={'entry_type': 'interest_income', 'amount': '4.34',
        'transaction_date': '2026-09-21', 'bank_account_id': bank_id, 'description': '虚构银行结息原件'})
    accounts = request('GET', '/api/bank-accounts')
    accounts = accounts['items'] if isinstance(accounts, dict) else accounts
    assert Decimal(str(next(a for a in accounts if a['id'] == bank_id)['balance'])) == Decimal('1244.34')
    record('A06', '8月服务9月17日收240，9月21日录入利息4.34', '真实资金与日期落地，公司资金1244.34元', {'sale': sale_result, 'interest': interest, 'bank_balance': '1244.34'})
    count_before = request('GET', '/api/invoices')['total']
    duplicate_results = []
    for name, pdf, original_id in originals:
        repeated = request('POST', '/api/intakes/upload', files={'file': (name, pdf, 'application/pdf')})
        assert repeated['duplicate'] and repeated['id'] == original_id
        duplicate_results.append({'filename': name, 'duplicate': repeated['duplicate'], 'linked_intake_id': repeated['id']})
    assert request('GET', '/api/invoices')['total'] == count_before == 3
    record('A02', '再次上传三份已执行业务的同文件资料', '均关联原收件，正式发票仍3张',
        {'duplicates': duplicate_results, 'invoice_count': count_before})
    task = next(t for t in todos() if t['kind'] == 'pending_certification')
    before = report()
    request('POST', '/api/business-todos/decision', json={'key': task['key'], 'as_of': '2026-10-24',
        'expected_fingerprint': task['fingerprint'], 'expected_revision': 0, 'action': 'defer', 'reason': '虚构用户决定暂缓核对抵扣，不核销税款'})
    assert next(t for t in todos() if t['key'] == task['key'])['status'] == 'deferred'
    assert report() == before
    record('A07', '未勾选专票暂缓核对', '未登记抵扣；暂缓持久保存且报表不变', {'task_key': task['key'], 'status': 'deferred'})
    asset = request('POST', '/api/fixed-assets', json={
"depreciation_method": '年限平均法', "accumulated_depreciation": 0, "status": '在用','asset_code': 'FICTIONAL-ACCEPTANCE-ASSET', 'name': '虚构自用折旧设备',
        'original_value': '1200', 'salvage_rate': '0', 'useful_life': 12, 'start_date': '2026-06-01', 'payment_method': 'private_advance', 'advancer_name': '虚构垫付人', 'tax_rate': '0'})
    dep = next(t for t in todos() if t['kind'] == 'missing_depreciation')
    assert dep['source']['periods'][:3] == ['2026-07', '2026-08', '2026-09']
    check = report()['precheck']
    assert any(issue['code'] == 'missing_depreciation' for issue in check['issues']), check
    for period in ('2026-07', '2026-08', '2026-09'):
        done = request('POST', f"/api/fixed-assets/{asset['id']}/depreciate", params={'period': period})
        assert done['amount'] == '100.00'
    repeated = request('POST', f"/api/fixed-assets/{asset['id']}/depreciate", params={'period': '2026-09'})
    assert repeated['amount'] == '100.00'
    assert row(report(), 'balance_sheet', 19)['end_amount'] == 300
    record('A08', '预检发现7—9月漏折旧，审阅后逐期计提并重复提交9月', '只计提300，不重复，未漏提醒', {'missing_periods': dep['source']['periods'], 'accumulated': 300})
    # 疑似测试库存用另一虚构账本，验证阻断与日志保存，不把其算入主案例。
    other = request('POST', '/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构异常来源验收', 'code': 'FICTIONAL-SUSPICIOUS'})
    oh = make_headers(operator='user', account_id=other['id'])
    product, _ = api_create_product(client, oh, name='虚构疑似测试库存')
    request('PUT', f'/api/inventory/{product}', headers=oh, json={'quantity': 1, 'unit_cost': '1000', 'adjust_date': '2026-09-15', 'reason': '调整测试，仅隔离验收'})
    suspicious = request('GET', '/api/financial-reports/cwbb-xqykjzz', headers=oh,
        params={'report_type': 'quarterly', 'date': '2026-09-30'})
    assert any(issue['code'] == 'suspicious_source' for issue in suspicious['precheck']['issues']), suspicious['precheck']
    assert suspicious['precheck']['ready'] is False
    suspicious_template = build_template()
    suspicious_form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    suspicious_preview = client.post('/api/export/cwbb-xqykjzz/preview', headers=oh, data=suspicious_form,
        files={'template': ('虚构异常来源模板.xls', suspicious_template)})
    assert suspicious_preview.status_code == 200, suspicious_preview.text
    assert suspicious_preview.json()['ready'] is False
    blocked_export = client.post('/api/export/cwbb-xqykjzz', headers=oh,
        data={**suspicious_form, 'expected_fingerprint': suspicious_preview.json()['fingerprint']},
        files={'template': ('虚构异常来源模板.xls', suspicious_template)})
    assert blocked_export.status_code == 422, blocked_export.text
    assert blocked_export.json()['error']['code'] == 'REPORT_NOT_READY'
    logs = request('GET', '/api/logs', headers=oh)['items']
    assert any('调整测试' in entry['detail'] for entry in logs)
    record('A09', '独立虚构账本录入标明调整测试的1000元库存', '提示疑似来源、预检不就绪并阻止模板导出；保留日志与凭证',
        {'precheck': suspicious['precheck'], 'template_preview': suspicious_preview.json(),
         'blocked_export_status': blocked_export.status_code, 'blocked_export_code': blocked_export.json()['error']['code'],
         'operation_log_retained': any('调整测试' in entry['detail'] for entry in logs)})
    q2 = intake('99990000000000000104', 'out', '100.00', '0.00', '2026-06-15', '虚构二季度收入.pdf')
    execute(q2, {'business_kind': 'sale', 'purpose': 'service', 'actual_date': '2026-06-15', 'delivery_completed': True,
        'partner_id': customer, 'amount_with_tax': '100', 'tax_amount': '0',
        'items': [{'product_id': service, 'quantity': 1, 'unit_price': '100', 'tax_rate': '0'}], 'settlement': 'unpaid'})
    current = report()
    assert row(current, 'income_statement', 1)['period_amount'] == 240
    assert row(current, 'income_statement', 1)['cumulative_amount'] == 340
    saved = request('POST', '/api/report-versions', json={'report_type': 'quarterly', 'date': '2026-09-30',
        'basis_note': '全部虚构业务，第三季度与全年累计分别核对', 'expected_fingerprint': current['prepared_fingerprint']})
    historical_pdf = make_pdf(['虚构累计少填第二季度收入100元', '利润表', '营业收入 1 240.00 240.00'])
    historical, _ = upload_evidence(client, saved, content=historical_pdf, filename='虚构历史报表原件.pdf')
    (output / '虚构历史报表原件.pdf').write_bytes(historical_pdf)
    body = review_body(saved, historical, values=[{'statement': 'income_statement', 'line_no': 1, 'column': 'cumulative_amount',
        'amount': '240', 'unit': '元', 'source': '虚构历史累计收入栏'}])
    request('POST', '/api/report-versions/evidence/review', json=body)
    detail = request('GET', f"/api/report-versions/{saved['id']}")
    diff = detail['history_comparisons'][0]['rows'][0]
    assert diff['current_difference'] == '-100.00'
    record('A10', '报表累计含第二季度100；回读虚构只填本期240的历史表', '累计340、本期240，导出前显示漏项100及来源', diff)
    taxcheck = request('GET', '/api/tax/check', params={'period': '2026-09', 'income_tax': '0.01'})
    assert taxcheck['all_passed'] is False
    assert next(check for check in taxcheck['checks'] if check['key'] == 'income_tax')['diff_exact'] == '0.01'
    taxmetrics = {'accrual_cumulative': '20', 'prepaid_cumulative': '10.01', 'due_current': '30', 'paid_current': '0', 'unit': '元', 'source': '虚构税款原件四个独立栏位'}
    body.update(expected_revision=1, tax_metrics=taxmetrics)
    request('POST', '/api/report-versions/evidence/review', json=body)
    detail = request('GET', f"/api/report-versions/{saved['id']}")
    taxes = {item['key']: item for item in detail['metric_comparisons'][0]['taxes']}
    assert taxes['accrual_cumulative']['status'] == 'mismatch'
    assert taxes['prepaid_cumulative']['status'] == 'missing_basis'
    assert taxes['due_current']['status'] == 'missing_basis'
    assert taxes['paid_current']['status'] == 'missing_basis'
    record('A11', '分别输入费用20、预缴10.01、应补30与实际0', '不以应补代费用，未知预缴账内依据保持未知，保留0.01差异', {'taxcheck': taxcheck, 'metrics': detail['metric_comparisons'][0]['taxes']})
    # 模拟错误截图经人工逐格抄录；系统不声称自动识别图片。
    body.update(expected_revision=2, values=[{'statement': 'balance_sheet', 'line_no': 10, 'column': 'end_amount',
        'amount': '225.40', 'unit': '元', 'source': '虚构错误截图原材料行期末列'},
        {'statement': 'balance_sheet', 'line_no': 1, 'column': 'start_amount', 'amount': str(row(current, 'balance_sheet', 1)['end_amount']), 'unit': '元', 'source': '虚构错误截图把期末填入年初'}])
    request('POST', '/api/report-versions/evidence/review', json=body)
    differences = request('GET', f"/api/report-versions/{saved['id']}")['history_comparisons'][0]['rows']
    assert differences[0]['difference'] == '-0.60'
    assert differences[1]['column'] == 'start_amount' and Decimal(differences[1]['difference']) != 0
    record('A12', '人工抄录虚构错误截图：原材料少0.60、期末填年初', '逐行列给出差额；更正后重新核对', differences)
    # 按原件人工更正两格，核对最新差额归零，同时保留之前错误抄录的版本。
    corrected_values = [
        {'statement': 'balance_sheet', 'line_no': 10, 'column': 'end_amount', 'amount': '226', 'unit': '元', 'source': '虚构更正版原材料行期末列'},
        {'statement': 'balance_sheet', 'line_no': 1, 'column': 'start_amount', 'amount': '1000', 'unit': '元', 'source': '虚构更正版年初资金栏'},
    ]
    body.update(expected_revision=3, values=corrected_values, tax_metrics=taxmetrics)
    request('POST', '/api/report-versions/evidence/review', json=body)
    corrected_detail = request('GET', f"/api/report-versions/{saved['id']}")
    corrected_rows = corrected_detail['history_comparisons'][0]['rows']
    assert all(item['current_difference'] == '0.00' for item in corrected_rows)
    reviewed = corrected_detail['evidence'][0]['reviews']
    assert [item['revision'] for item in reviewed] == [1, 2, 3, 4]
    assert reviewed[2]['payload']['values'][0]['amount'] == '225.40'
    assert reviewed[3]['payload']['values'] == corrected_values
    record('A12', '保存人工更正版并再次回读历史版本', '最新差额归零，先前错录版本及其0.60差额仍可追溯',
        {'corrected_rows': corrected_rows, 'review_revisions': [item['revision'] for item in reviewed], 'prior_error': reviewed[2]['payload']['values']})
    # 依据虚构账簿业务和独立手算值填写，避免用系统返回值充当预期结果。
    expected_assets = [
        {'quarter': 1, 'opening_amount': '0.100000', 'closing_amount': '0.100000', 'unit': '万元', 'source': '虚构申报表第一季度资产栏'},
        {'quarter': 2, 'opening_amount': '0.100000', 'closing_amount': '0.230000', 'unit': '万元', 'source': '虚构申报表第二季度资产栏'},
        {'quarter': 3, 'opening_amount': '0.230000', 'closing_amount': '0.360034', 'unit': '万元', 'source': '虚构申报表第三季度资产栏'},
    ]
    body.update(expected_revision=4, values=[], tax_metrics=taxmetrics, asset_quarters=expected_assets)
    request('POST', '/api/report-versions/evidence/review', json=body)
    metrics = request('GET', f"/api/report-versions/{saved['id']}")['metric_comparisons'][0]
    assert len(metrics['assets']['rows']) == 6 and metrics['assets']['missing_quarters'] == []
    assert all(value['difference'] == '0.00' for value in metrics['assets']['rows'])
    expected_by_cell = {f"Q{q['quarter']}.{column}": str((Decimal(q[amount]) * 10000).quantize(Decimal('0.01')))
        for q in expected_assets for column, amount in [('opening_amount', 'opening_amount'), ('closing_amount', 'closing_amount')]}
    actual_by_cell = {f"Q{item['quarter']}.{item['column']}": item['external_amount'] for item in metrics['assets']['rows']}
    assert actual_by_cell == expected_by_cell
    record('A13', '用独立手算值按万元录入前三季度各自期初期末资产', '6格与已确认账簿逐格核对，不用系统返回值生成预期',
        {'expected_cells': expected_by_cell, 'comparison': metrics['assets']})
    template = build_template()
    preview = request('POST', f"/api/report-versions/{saved['id']}/export/preview", files={'template': ('虚构模板.xls', template)})
    assert preview['ready'], preview
    exported = client.post(f"/api/report-versions/{saved['id']}/export", headers=h,
        files={'template': ('虚构模板.xls', template)}, data={'expected_fingerprint': preview['fingerprint']})
    assert exported.status_code == 200, exported.text
    book = xlrd.open_workbook(file_contents=exported.content)
    assert book.sheet_by_name('利润表').cell_value(8, 4) == 240
    assert book.sheet_by_name('利润表').cell_value(8, 6) == 340
    (output / 'fictional-report.xls').write_bytes(exported.content)
    returned_pdf = make_pdf(['虚构用户回传报表PDF', '所属期：2026年第三季度', '本期营业收入：240元', '累计营业收入：340元'])
    returned_report, _ = upload_evidence(client, saved, content=returned_pdf, filename='虚构回传报表PDF.pdf')
    (output / '虚构回传报表PDF.pdf').write_bytes(returned_pdf)
    request('POST', '/api/report-versions/declaration', json={'version_id': saved['id'], 'submission_kind': 'financial_report',
        'submitted_on': '2026-10-23', 'note': '虚构用户表示报送，但无回执'})
    assert any(t['kind'] == 'missing_receipt' for t in todos())
    assert request('GET', f"/api/report-versions/{saved['id']}")['submission_status'] == 'user_declared'
    record('A14', '回读实际xls、保存虚构回传报表PDF和有日期的报送声明',
        '模板导出与回传PDF分开留存；无成功回执时仍显示待办，不认定已缴款',
        {'export_sha256': hashlib.sha256(exported.content).hexdigest(), 'exported_template_type': 'xls',
         'returned_pdf_evidence_id': returned_report['id'], 'submission_status': 'user_declared'})
    # 继续回读外部失败、重试成功与实际缴款证明，均不改会计余额。
    body.update(expected_revision=5, tax_metrics=taxmetrics)
    request('POST', '/api/report-versions/evidence/review', json=body)
    assert next(t for t in todos() if t['kind'] == 'pending_payment')['source']['remaining_proof'] == '30.00'
    before_proofs = report()
    failure_pdf = make_pdf(['虚构首次报送失败回执原件', '状态：失败'])
    receipt, failure_pdf = upload_evidence(client, saved, kind='submission_receipt', content=failure_pdf, filename='虚构首次失败回执.pdf')
    receipt_review = review_body(saved, receipt, receipt_no='FICTIONAL-ACCEPTANCE-RECEIPT', occurred_on='2026-10-23', outcome='failure', submission_kind='financial_report')
    request('POST', '/api/report-versions/evidence/review', json=receipt_review)
    failed_state = next(t for t in todos() if t['kind'] == 'missing_receipt')
    assert failed_state['status'] == 'execution_failed'
    success_pdf = make_pdf(['虚构重试成功回执原件', '状态：成功'])
    retry_receipt, retry_pdf = upload_evidence(client, saved, kind='submission_receipt', content=success_pdf, filename='虚构重试成功回执.pdf')
    retry_review = review_body(saved, retry_receipt, receipt_no='FICTIONAL-ACCEPTANCE-RETRY-RECEIPT', occurred_on='2026-10-24',
        outcome='success', submission_kind='financial_report', note='已核对虚构重试成功回执')
    request('POST', '/api/report-versions/evidence/review', json=retry_review)
    assert not any(t['kind'] == 'missing_receipt' for t in todos())
    proof, payment_pdf = upload_evidence(client, saved, kind='payment_receipt', content=make_pdf(['虚构实际缴款原件30元']), filename='虚构缴款原件.pdf')
    request('POST', '/api/report-versions/evidence/review', json=review_body(saved, proof,
        receipt_no='FICTIONAL-ACCEPTANCE-PAYMENT', occurred_on='2026-10-24', outcome='success', tax_kind='income_tax', amount='30', amount_unit='元'))
    assert not any(t['kind'] == 'pending_payment' for t in todos())
    assert report() == before_proofs
    final = request('GET', f"/api/report-versions/{saved['id']}")
    assert final['submission_status'] == 'receipt_confirmed'
    assert final['confirmed_income_tax_paid'] == '30.00'
    (output / '虚构首次失败回执.pdf').write_bytes(failure_pdf)
    (output / '虚构重试成功回执.pdf').write_bytes(retry_pdf)
    (output / '虚构缴款原件.pdf').write_bytes(payment_pdf)
    (output / 'final-version.json').write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding='utf-8')
    evidence[-1]['actual'].update(first_receipt_status=failed_state['status'], retry_receipt_status=final['submission_status'],
        failure_evidence_id=receipt['id'], retry_evidence_id=retry_receipt['id'], confirmed_payment='30.00', proof_changed_books=False)
    (output / 'acceptance-A01-A14.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
    assert {item['case'] for item in evidence} == {f'A{index:02}' for index in range(1, 15)}
