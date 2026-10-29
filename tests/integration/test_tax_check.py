"""通过软件和助手公开入口核对税务金额，全部使用隔离账本。"""
from datetime import date, datetime
from decimal import Decimal

from helpers import make_headers, get_account_id
import pytest

import models
import models_finance
from services.taxpayer_history import record_type_change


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


def _switch_identity(db, effective_date=date(2026, 6, 17)):
    account = db.query(models.Account).filter(models.Account.id == 1).one()
    record_type_change(db, account, "general",
                       effective_date=effective_date, basis="税务事项通知书")
    db.commit()


def _out_invoice(db, invoice_no, issue_date, revenue, rate):
    tax = (revenue * rate).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="out",
        invoice_type="ordinary", tax_rate_l1=rate,
        amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
    ))
    db.commit()


def _vat_snapshot(db, period, taxpayer_type, start, end, revenue):
    tax = (revenue * Decimal("0.01")).quantize(Decimal("0.01"))
    db.add(models_finance.VATDeclaration(
        account_id=1, period=period, taxpayer_type=taxpayer_type,
        total_revenue_l1=revenue, output_tax_l1=tax,
        input_tax_l1=Decimal("0.00"), vat_payable_l1=tax,
        carry_forward_l1=Decimal("0.00"), period_start=start, period_end=end,
        snapshot_at=datetime(2026, 7, 1, 9, 0),
    ))
    db.commit()


class TestSwitchMonthInvoiceRanges:
    """切换月核对按申报身份段取发票区间，6/16 与 6/17 分属不同核对。"""

    def test_june_and_q2_use_their_own_invoice_ranges(self, client, db):
        _switch_identity(db)
        _out_invoice(db, "OUT-0616", date(2026, 6, 16), Decimal("1000.00"), Decimal("0.01"))
        _out_invoice(db, "OUT-0617", date(2026, 6, 17), Decimal("3000.00"), Decimal("0.06"))
        _vat_snapshot(db, "2026-Q2", "small_scale",
                      date(2026, 4, 1), date(2026, 6, 16), Decimal("1000.00"))
        _vat_snapshot(db, "2026-06", "general",
                      date(2026, 6, 17), date(2026, 6, 30), Decimal("3000.00"))

        may = client.get('/api/tax/check', params={'period': '2026-05'}, headers=headers())
        assert may.status_code == 200, may.text
        may_data = may.json()
        assert [line['invoice_no'] for line in may_data['invoice_lines']] == ['OUT-0616']
        may_checks = {row['key']: row for row in may_data['checks']}
        assert may_checks['sales']['period_start'] == '2026-04-01'
        assert may_checks['sales']['period_end'] == '2026-06-16'
        assert may_checks['sales']['status'] == 'ok'
        assert may_checks['sales']['book_exact'] == '1000.00'
        assert may_checks['sales']['declared_exact'] == '1000.00'

        june = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
        assert june.status_code == 200, june.text
        june_data = june.json()
        assert [line['invoice_no'] for line in june_data['invoice_lines']] == ['OUT-0617']
        june_checks = {row['key']: row for row in june_data['checks']}
        assert june_checks['sales']['period_start'] == '2026-06-17'
        assert june_checks['sales']['period_end'] == '2026-06-30'
        assert june_checks['sales']['status'] == 'ok'
        assert june_checks['sales']['book_exact'] == '3000.00'
        assert june_checks['sales']['declared_exact'] == '3000.00'

    def test_double_switch_month_cannot_resolve_unique_period(self, client, db):
        _switch_identity(db, effective_date=date(2026, 6, 10))
        account = db.query(models.Account).filter(models.Account.id == 1).one()
        record_type_change(db, account, "small_scale",
                           effective_date=date(2026, 6, 20), basis="again")
        db.commit()

        response = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
        assert response.status_code == 422, response.text
        error = response.json()['error']
        assert error['code'] == 'VALIDATION_ERROR'
        assert '多次切换' in error['message']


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


def _in_invoice(db, invoice_no, issue_date, amount, rate):
    tax = (amount * rate).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="in",
        invoice_type="special", tax_rate_l1=rate,
        amount_without_tax_l1=amount, tax_amount_l1=tax,
        amount_with_tax_l1=amount + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        certification_status_l3="certified",
        counterparty_name="虚构供应商", seller_name="虚构供应商", buyer_name="测试账本",
    ))
    db.commit()


class TestSwitchQuarterReportSegments:
    """切换季报表按身份段切窗：6% 一般发票不再按小规模校验，进项税计入。"""

    def test_quarter_and_month_reports_sum_both_identities(self, client, db):
        _switch_identity(db)
        _out_invoice(db, "OUT-0616", date(2026, 6, 16), Decimal("1000.00"), Decimal("0.01"))
        _out_invoice(db, "OUT-0620", date(2026, 6, 20), Decimal("3000.00"), Decimal("0.06"))
        _in_invoice(db, "IN-0620", date(2026, 6, 20), Decimal("1000.00"), Decimal("0.06"))

        check = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
        assert check.status_code == 200, check.text
        check_data = check.json()
        assert sorted(line['invoice_no'] for line in check_data['invoice_lines']) == [
            'IN-0620', 'OUT-0620']
        check_rows = {row['key']: row for row in check_data['checks']}
        assert check_rows['sales']['period_start'] == '2026-06-17'
        assert check_rows['sales']['book_exact'] == '3000.00'
        assert check_rows['input_vat']['book_exact'] == '60.00'

        quarter = client.get('/api/tax-report', params={'year': 2026, 'quarter': 2},
                             headers=headers())
        assert quarter.status_code == 200, quarter.text
        quarter_data = quarter.json()
        assert Decimal(str(quarter_data['output_total'])) == Decimal('4000.00')
        assert Decimal(str(quarter_data['output_tax_l1'])) == Decimal('190.00')
        assert Decimal(str(quarter_data['input_total'])) == Decimal('1000.00')
        assert Decimal(str(quarter_data['input_tax_l1'])) == Decimal('60.00')
        assert Decimal(str(quarter_data['tax_payable'])) == Decimal('120.00')
        assert quarter_data['taxpayer_type'] == 'general'
        assert quarter_data['period_start'] == '2026-04-01'
        assert quarter_data['period_end'] == '2026-06-30'
        assert sorted(item['invoice_no'] for item in quarter_data['invoice_list']) == [
            'IN-0620', 'OUT-0616', 'OUT-0620']

        month = client.get('/api/tax-report/monthly', params={'year': 2026, 'month': 6},
                           headers=headers())
        assert month.status_code == 200, month.text
        month_data = month.json()
        assert Decimal(str(month_data['output_total'])) == Decimal('4000.00')
        assert Decimal(str(month_data['output_tax_l1'])) == Decimal('190.00')
        assert Decimal(str(month_data['input_total'])) == Decimal('1000.00')
        assert Decimal(str(month_data['input_tax_l1'])) == Decimal('60.00')
        assert Decimal(str(month_data['tax_payable'])) == Decimal('120.00')
        assert month_data['taxpayer_type'] == 'general'
        assert sorted(item['invoice_no'] for item in month_data['invoice_list']) == [
            'IN-0620', 'OUT-0616', 'OUT-0620']


def test_legacy_vat_snapshot_is_not_compared(client, db):
    """旧口径快照区间与当前身份边界不一致时，不参与核对。"""
    account_id = get_account_id()
    account = db.query(models.Account).filter(models.Account.id == account_id).one()
    record_type_change(db, account, "general",
                       effective_date=date(2026, 6, 17), basis="测试身份切换")
    db.add(models_finance.VATDeclaration(
        account_id=account_id, period="2026-06", taxpayer_type="general",
        total_revenue_l1=Decimal("4000"), output_tax_l1=Decimal("0"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("0"),
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
    ))
    db.commit()

    response = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    checks = {row['key']: row for row in data['checks']}
    assert checks['sales']['status'] == 'no_data'
    assert checks['sales']['declared'] is None
    assert any("旧口径" in warning for warning in data['warnings'])
