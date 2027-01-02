"""通过上传、预检和下载入口核对用户选择的税务模板，不读取真实本地资料。"""
from io import BytesIO
import xlrd
import pytest
from xlutils.copy import copy

from helpers import make_headers
from tests.helpers import headers
from tests.fixtures.report_xls_template import build_template
from tests.fixtures.report_export_preconditions import save_prior_year_for_export




def test_selected_template_preview_and_export_preserve_columns_negative_amounts_and_styles(client):
    save_prior_year_for_export(client, headers())
    expense = client.post('/api/expenses', json={
        "functional_category": '管理费用','category': '房租', 'amount': '123.45',
        'expense_date': '2026-07-01', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert expense.status_code == 200, expense.text
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form,
        files={'template': ('自选月季报.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data['ready'] is True, data
    assert data['fingerprint']
    assert data['template']['filename'] == '自选月季报.xls'
    assert data['report']['period_start'] == '2026-07-01'
    exported = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': data['fingerprint']},
        files={'template': ('自选月季报.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert exported.status_code == 200, exported.text
    workbook = xlrd.open_workbook(file_contents=exported.content, formatting_info=True)
    income = workbook.sheet_by_name('利润表')
    assert income.cell_value(8 + 14 - 1, 4) == 123.45
    assert income.cell_value(8 + 30 - 1, 4) == -123.45
    assert income.cell_value(8 + 30 - 1, 6) == -123.45
    assert income.cell_value(8 + 30 - 1, 2) == 30
    assert income.cell_value(3, 2) == '2026-07-01'
    assert income.cell_value(4, 2) == '2026-09-30'
    xf = workbook.xf_list[income.cell_xf_index(8 + 30 - 1, 4)]
    assert workbook.format_map[xf.format_key].format_str == '#,##0.00;[Red]-#,##0.00'


def test_preview_fingerprint_cannot_be_reused_in_identical_other_account(client):
    opening_data = {"cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'bank_balance': '1.00', 'paid_in_capital': '1.00'}
    assert client.post('/api/opening-balances', json=opening_data, headers=headers()).status_code == 200
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form,
        files={'template': ('模板.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    other = client.post('/api/accounts', json={"type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': preview.json()['report']['taxpayer_name'], 'code': 'REPORT-PREVIEW-OTHER'}, headers=headers())
    assert other.status_code == 200, other.text
    other_headers = make_headers(operator='user', account_id=other.json()['id'])
    assert client.post('/api/opening-balances', json=opening_data, headers=other_headers).status_code == 200
    exported = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('模板.xls', template)}, headers=other_headers)
    assert exported.status_code == 409, exported.text[:100]
    assert exported.json()['error']['code'] == 'REPORT_PREVIEW_STALE'


def replace_cell(content, sheet_name, row, col, value):
    book = xlrd.open_workbook(file_contents=content, formatting_info=True)
    workbook = copy(book)
    workbook.get_sheet(book.sheet_names().index(sheet_name)).write(row, col, value)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


@pytest.mark.parametrize('sheet_name,row,col,value', [
    ('资产负债表', 0, 8, '金额单位：千元'),
    ('利润表', 6, 4, '上年金额'),
    ('利润表', 9, 2, 1),
    ('利润表', 4, 0, '未知日期表头'),
])
def test_ambiguous_or_wrong_unit_template_is_rejected_with_reason(client, sheet_name, row, col, value):
    template = replace_cell(build_template(), sheet_name, row, col, value)
    response = client.post('/api/export/cwbb-xqykjzz/preview', data={'report_type': 'quarterly', 'date': '2026-09-30'},
        files={'template': ('不匹配模板.xls', template)}, headers=headers())
    assert response.status_code == 422, response.text[:100]
    assert response.json()['error']['code'] == 'REPORT_TEMPLATE_INVALID'
    assert response.json()['error']['data']['reason']


def test_annual_columns_use_current_and_prior_year_values(client):
    for day, amount in [('2025-06-12', '70.00'), ('2026-07-12', '123.45')]:
        expense = client.post('/api/expenses', json={
            "functional_category": '管理费用','category': '房租', 'amount': amount,
            'expense_date': day, 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
        assert expense.status_code == 200, expense.text
    save_prior_year_for_export(client, headers())
    template = build_template(annual=True)
    form = {'report_type': 'annual', 'date': '2026-12-31'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form, files={'template': ('年报.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    assert preview.json()['ready'] is True, preview.json()['report']['precheck']
    response = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('年报.xls', template)}, headers=headers())
    assert response.status_code == 200, response.text[:100]
    sheet = xlrd.open_workbook(file_contents=response.content).sheet_by_name('利润表')
    assert sheet.cell_value(8 + 30 - 1, 4) == -123.45
    assert sheet.cell_value(8 + 30 - 1, 6) == -70.00


@pytest.mark.parametrize('changed', ['report', 'template', 'period'])
def test_report_template_or_period_change_requires_new_preview(client, changed):
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form, files={'template': ('模板.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    if changed == 'report':
        expense = client.post('/api/expenses', json={
            "functional_category": '管理费用','category': '房租', 'amount': '12.34',
            'expense_date': '2026-09-12', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
        assert expense.status_code == 200, expense.text
    elif changed == 'template':
        revised = replace_cell(template, '资产负债表', 0, 0, '资产负债表（已修订）')
        assert revised != template, "模板内容未变化"
        template = revised
    else:
        assert changed == 'period', changed
        form['date'] = '2026-06-30'
    response = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('模板.xls', template)}, headers=headers())
    assert response.status_code == 409, response.text[:100]
    assert response.json()['error']['code'] == 'REPORT_PREVIEW_STALE'


def test_not_applicable_rows_export_blank_while_zero_rows_are_written(client):
    """正对照（#248 D1）：同一张模板、同一份导出里，「这个事实是零」照写 0.00，
    「没有这个事实」（1411 未建账）必须留空——写 0 与留空在导出产物里可区分。"""
    save_prior_year_for_export(client, headers())
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行',
        'account_number': 'NA-EXPORT'}, headers=headers())
    assert bank.status_code == 200, bank.text
    entry = client.post('/api/bank/entry', json={'entry_type': 'interest_income', 'amount': '1.00',
        'transaction_date': '2026-09-21', 'bank_account_id': bank.json()['id']}, headers=headers())
    assert entry.status_code == 200, entry.text
    template = build_template(amount_prefill=None)
    form = {'report_type': 'monthly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form,
        files={'template': ('空格模板.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert preview.status_code == 200, preview.text
    assert preview.json()['ready'] is True, preview.json()['report']['precheck']
    exported = client.post('/api/export/cwbb-xqykjzz',
        data={**form, 'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('空格模板.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert exported.status_code == 200, exported.text[:200]
    sheet = xlrd.open_workbook(file_contents=exported.content, formatting_info=True).sheet_by_name('资产负债表')
    line_rows = {int(sheet.cell_value(row, 2)): row for row in range(sheet.nrows)
                 if isinstance(sheet.cell_value(row, 2), float) and sheet.cell_value(row, 2) == int(sheet.cell_value(row, 2))}
    zero_cell = sheet.cell(line_rows[12], 4)   # 库存商品：科目存在，0.00 是有依据的金额值
    assert zero_cell.ctype == xlrd.XL_CELL_NUMBER and zero_cell.value == 0.0, zero_cell
    blank_cell = sheet.cell(line_rows[13], 4)  # 周转材料：本账套无 1411，留空
    assert blank_cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK), blank_cell
    assert blank_cell.value in ('', None), blank_cell


def test_pending_classification_cannot_be_exported_as_zero(client):
    opening = client.post('/api/opening-balances', json={"cash_balance": 0, "bank_balance": 0, "accounts_receivable": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False, 'date': '2026-01-01', 'inventory_value': '113.00', 'paid_in_capital': '113.00'}, headers=headers())
    assert opening.status_code == 200, opening.text
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form, files={'template': ('模板.xls', template)}, headers=headers())
    assert preview.status_code == 200, preview.text
    assert preview.json()['ready'] is False
    response = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': preview.json()['fingerprint']},
        files={'template': ('模板.xls', template)}, headers=headers())
    assert response.status_code == 422, response.text[:100]
    assert response.json()['error']['code'] == 'REPORT_NOT_READY'


@pytest.mark.parametrize('report_type', ['monthly', 'quarterly', 'annual'])
def test_no_template_prompts_user_to_select_instead_of_using_fixed_directory(client, report_type):
    response = client.get('/api/export/cwbb-xqykjzz', params={'report_type': report_type, 'date': '2026-09-30'}, headers=headers())
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'REPORT_TEMPLATE_REQUIRED'
    assert '选择' in response.json()['error']['message']


@pytest.mark.parametrize('day', ['0001-01-01', '9999-12-31', '2026-02-30', '1790726400'])
def test_template_preview_uses_same_calendar_validation_as_report_and_assistant(client, day):
    response = client.post('/api/export/cwbb-xqykjzz/preview', data={'report_type': 'quarterly', 'date': day},
        files={'template': ('模板.xls', build_template())}, headers=headers())
    assert response.status_code == 422, response.text[:100]
    assert response.json()['error']['code'] == 'REPORT_SELECTION_INVALID'


def test_official_monthly_template_metadata_aliases_are_recognized(client):
    """官方月季报模板用“所属期起/止”短标签，须与全称同样被识别并完成导出回读"""
    from pathlib import Path
    save_prior_year_for_export(client, headers())
    template_path = Path(__file__).resolve().parents[2] / 'docs' / '财务报表报送与信息采集（小企业会计准则）月季报.xls'
    template = template_path.read_bytes()
    form = {'report_type': 'monthly', 'date': '2026-10-31'}
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form,
        files={'template': ('月季报.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data['fingerprint']
    exported = client.post('/api/export/cwbb-xqykjzz', data={**form, 'expected_fingerprint': data['fingerprint']},
        files={'template': ('月季报.xls', template, 'application/vnd.ms-excel')}, headers=headers())
    assert exported.status_code == 200, exported.text
    book = xlrd.open_workbook(file_contents=exported.content)
    assert any('资产负债表' in name for name in book.sheet_names())
