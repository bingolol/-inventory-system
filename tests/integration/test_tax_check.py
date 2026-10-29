"""通过软件和助手公开入口核对税务金额，全部使用隔离账本。"""
from datetime import date, datetime

from helpers import make_headers, get_account_id
import pytest


def headers():
    return make_headers(operator='user', account_id=get_account_id())


def test_missing_external_amount_is_explained_and_explicit_zero_is_comparable(client):
    response = client.get('/api/tax/check', params={'period': '2026-09', 'sales': '0',
        'output_vat': '12.34', 'vat_payable_l1': '0'}, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    checks = {row['key']: row for row in data['checks']}
    assert checks['sales']['status'] == 'ok'
    assert checks['sales']['declared'] == 0
    assert checks['output_vat']['status'] == 'mismatch'
    assert checks['output_vat']['book'] == 0
    assert checks['output_vat']['diff'] == 12.34
    assert checks['input_vat']['status'] == 'no_data'
    assert checks['input_vat']['declared'] is None
    assert checks['input_vat']['diff'] is None
    assert '未填写' in checks['input_vat']['reason']
    assert checks['vat_payable_l1']['status'] == 'ok'
    assert checks['sales']['period_start'] == '2026-07-01'
    assert checks['sales']['period_end'] == '2026-09-30'
    assert checks['income_tax']['period_start'] == '2026-09-01'
    assert '应补' in checks['income_tax']['basis']
    assert data['all_passed'] is False


@pytest.mark.parametrize('params', [
    {'sales': 'nan'}, {'sales': 'inf'}, {'sales': '-inf'}, {'sales': '1.001'},
    {'sales': '10000000000000000000'}, {'period': '2026-13'}, {'period': '0000-01'},
    {'vat_payable': '0'},
])
def test_invalid_amount_period_or_misspelled_field_is_actionable(client, params):
    response = client.get('/api/tax/check', params={'period': '2026-09', **params}, headers=headers())
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'TAX_CHECK_PARAMETERS_INVALID'


def test_assistant_and_software_return_identical_readonly_results(client):
    from mcp_server import tools
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account({'account_id': get_account_id(), 'instance_id': identity['instance_id']})
    args = {'period': '2026-09', 'sales': '0', 'surcharge': '10.51', 'vat_payable_l1': '0'}
    result = tools.TOOL_HANDLERS['check_tax'](args)
    web = client.get('/api/tax/check', params=args, headers=headers())
    assert web.status_code == 200, web.text
    assert result == web.json()
    assert tools.TOOL_HANDLERS['check_tax'](args) == result
    assert not client.get('/api/invoices', headers=headers()).json()['items']
    assert any(tool['name'] == 'check_tax' for tool in tools.TOOL_TEMPLATES)


def test_other_account_without_ledger_is_missing_and_assistant_cannot_override_account(client, db):
    from mcp_server import tools
    from errors import BusinessError
    from models import TaxpayerTypeHistory
    other = client.post('/api/accounts', json={'name': '虚构未初始化账本', 'code': 'TAX-CHECK-OTHER'}, headers=headers())
    assert other.status_code == 200, other.text
    other_id = other.json()['id']
    db.add(TaxpayerTypeHistory(
        account_id=other_id, taxpayer_type_l3="small_scale",
        effective_period="2020-01", effective_date=date(2020, 1, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 1, 1),
    ))
    db.commit()
    args = {'period': '2026-09', 'income_tax': '0'}
    other_headers = make_headers(operator='user', account_id=other_id)
    response = client.get('/api/tax/check', params=args, headers=other_headers)
    assert response.status_code == 200, response.text
    result = response.json()
    row = next(row for row in result['checks'] if row['key'] == 'income_tax')
    assert row['status'] == 'no_data'
    assert row['book'] is None
    assert row['declared'] == 0
    assert row['diff'] is None
    assert '缺少会计账簿' in row['reason']
    original = client.get('/api/tax/check', params=args, headers=headers()).json()
    assert next(row for row in original['checks'] if row['key'] == 'income_tax')['status'] == 'ok'
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account({'account_id': other_id, 'instance_id': identity['instance_id']})
    assert tools.TOOL_HANDLERS['check_tax'](args) == result
    assert tools.TOOL_HANDLERS['check_tax'](args) == result
    with pytest.raises(BusinessError) as failure:
        tools.TOOL_HANDLERS['check_tax']({**args, 'account_id': get_account_id()})
    assert failure.value.code.value == 'TAX_CHECK_PARAMETERS_INVALID'
    invalid = client.get('/api/tax/check', params=args, headers=make_headers(operator='user', account_id=999999))
    assert invalid.status_code == 404, invalid.text


def test_nonzero_book_profit_month_scope_and_readonly_query(client):
    for day, amount in [('2026-08-12', '40.00'), ('2026-09-12', '123.45')]:
        response = client.post('/api/expenses', json={'category': '房租', 'amount': amount,
            'expense_date': day, 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
        assert response.status_code == 200, response.text
    before = client.get('/api/finance/journal/moves', headers=headers()).json()
    params = {'period': '2026-09', 'gross_profit': '-123.40'}
    response = client.get('/api/tax/check', params=params, headers=headers())
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()['checks'] if row['key'] == 'gross_profit')
    assert row['book'] == -123.45
    assert row['declared'] == -123.40
    assert row['diff'] == 0.05
    assert row['status'] == 'mismatch'
    assert client.get('/api/tax/check', params=params, headers=headers()).json() == response.json()
    assert client.get('/api/finance/journal/moves', headers=headers()).json() == before


def test_largest_supported_external_amount_keeps_every_cent(client):
    response = client.get('/api/tax/check', params={'period': '2026-09', 'sales': '99999999999999.99'}, headers=headers())
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()['checks'] if row['key'] == 'sales')
    assert row['book_exact'] == '0.00'
    assert row['declared_exact'] == '99999999999999.99'
    assert row['diff_exact'] == '99999999999999.99'


def test_invoice_lines_list_output_and_certified_input_only(client):
    """核对结果附属期发票明细：销项逐票列出，未认证进项专票不进抵扣口径"""
    # 默认账本为小规模纳税人：销项票面税率取系统自动支持的 1%
    for no, direction, itype, day in (('OUT-1', 'out', 'special', '2026-09-05'),
                                      ('OUT-2', 'out', 'ordinary', '2026-09-15'),
                                      ('IN-1', 'in', 'special', '2026-09-20')):
        response = client.post('/api/invoices', json={
            'invoice_no': no, 'direction': direction, 'invoice_type': itype,
            'tax_rate': '0.01', 'amount_without_tax': '100.00', 'tax_amount': '1.00',
            'amount_with_tax': '101.00', 'counterparty_name': '虚构核对对方',
            'issue_date': f'{day}T00:00:00'}, headers=headers())
        assert response.status_code == 200, response.text
    response = client.get('/api/tax/check', params={'period': '2026-09'}, headers=headers())
    assert response.status_code == 200, response.text
    lines = response.json()['invoice_lines']
    out_lines = [line for line in lines if line['direction'] == 'out']
    in_lines = [line for line in lines if line['direction'] == 'in']
    assert sorted(line['invoice_no'] for line in out_lines) == ['OUT-1', 'OUT-2']
    assert all(line['tax_amount_exact'] == '1.00' for line in out_lines)
    assert in_lines == []  # 未认证专票不计入进项抵扣口径
    checks = {row['key']: row for row in response.json()['checks']}
    assert checks['sales']['book_exact'] == '200.00'
    assert checks['output_vat']['book_exact'] == '2.00'
