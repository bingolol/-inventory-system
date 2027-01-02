"""通过软件和助手公开入口核对税务金额，全部使用隔离账本。"""
from datetime import date, datetime
import uuid
from decimal import Decimal

from test_support.ledger_binding import discovered_test_selection
from helpers import add_order_action, make_headers, get_account_id, get_entity_id
from tests.helpers import headers
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
import pytest

import models
import models_finance
from services.taxpayer_history import record_type_change




def test_missing_external_amount_is_explained_and_explicit_zero_is_comparable(client):
    # 小规模销项核对基数只含专票，外部对照与一般纳税人共用 output_vat 单字段（D-07）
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


def test_assistant_and_software_return_identical_readonly_results(client, authenticated_cash_mcp):
    from mcp_server import tools
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
    args = {'period': '2026-09', 'sales': '0', 'surcharge': '10.51', 'vat_payable_l1': '0'}
    result = tools.TOOL_HANDLERS['check_tax'](args)
    web = client.get('/api/tax/check', params=args, headers=headers())
    assert web.status_code == 200, web.text
    assert result == web.json()
    assert tools.TOOL_HANDLERS['check_tax'](args) == result
    assert not client.get('/api/invoices', headers=headers()).json()['items']
    assert any(tool['name'] == 'check_tax' for tool in tools.TOOL_TEMPLATES)


def test_other_account_without_ledger_is_missing_and_assistant_cannot_override_account(
        client, db, authenticated_cash_mcp):
    from mcp_server import tools
    from errors import BusinessError
    from models import TaxpayerTypeHistory
    # The current account-creation API always initializes a ledger. Model
    # the historical account-without-GL case explicitly in the isolated DB.
    from test_support.auth import ensure_test_admin
    other = models.Account(name='虚构未初始化账本', code='TAX-CHECK-OTHER',
                           type='company', taxpayer_type_l3='small_scale',
                           urban_tax_rate_tier_l3='city')
    db.add(other)
    db.commit()
    other_id = other.id
    ensure_test_admin(db, account_id=other_id)
    db.add(TaxpayerTypeHistory(
        account_id=other_id, taxpayer_type_l3="small_scale",
        effective_period="2020-01", effective_date=date(2020, 1, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 1, 1),
    is_initial=False,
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
    tools.set_current_account(discovered_test_selection(tools, {'account_id': other_id, 'instance_id': identity['instance_id']}))
    assert tools.TOOL_HANDLERS['check_tax'](args) == result
    with pytest.raises(BusinessError) as failure:
        tools.TOOL_HANDLERS['check_tax']({**args, 'account_id': get_account_id()})
    assert failure.value.code.value == 'TAX_CHECK_PARAMETERS_INVALID'
    # 有权查看的真实账本已在上面断言“缺少会计账簿”，不能与无效绑定混淆。
    # 缺 UID 的现有账本和不存在的数字号统一拒绝，不泄露该数字号是否存在。
    invalid = []
    for aid in (other_id, 999999):
        response = client.request('GET', '/api/tax/check', params=args,
                                  headers=make_headers(operator='user', account_id=aid),
                                  bind_ledger=False)
        assert response.status_code == 409, response.text
        error = response.json()['error']
        assert error['code'] == 'LEDGER_IDENTITY_MISMATCH'
        assert error['data'] == {}
        invalid.append(error)
    assert invalid[0] == invalid[1]


def test_nonzero_book_profit_month_scope_and_readonly_query(client):
    for day, amount in [('2026-08-12', '40.00'), ('2026-09-12', '123.45')]:
        response = client.post('/api/expenses', json={
            "functional_category": '管理费用','category': '房租', 'amount': amount,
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


def _reverse_switch_identity(db):
    """反向切换：2026-04-01 起一般纳税人，2026-06-17 切回小规模。"""
    account = db.query(models.Account).filter(models.Account.id == 1).one()
    record_type_change(db, account, "general",
                       effective_date=date(2026, 4, 1), basis="转正税务事项通知书")
    record_type_change(db, account, "small_scale",
                       effective_date=date(2026, 6, 17), basis="转回小规模通知书")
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
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    ))
    db.commit()


def _vat_snapshot(db, period, taxpayer_type, start, end, revenue):
    tax = (revenue * Decimal("0.01")).quantize(Decimal("0.01"))
    db.add(models_finance.VATDeclaration(
               verification_status='pending',
        account_id=1, period=period, taxpayer_type=taxpayer_type,
        total_revenue_l1=revenue, output_tax_l1=tax,
        input_tax_l1=Decimal("0.00"), vat_payable_l1=tax,
        carry_forward_l1=Decimal("0.00"), period_start=start, period_end=end,
        snapshot_at=datetime(2026, 7, 1, 9, 0),
    ))
    db.commit()


@pytest.mark.usefixtures("fresh_tables")
class TestSwitchMonthInvoiceRanges:
    """切换月核对按申报身份段拆窗，一次返回两段（与 #82 declaration-status 对齐）。"""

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

        # 前向切换月也返回两段：一般段 6/17–6/30 与小规模段（Q2，窗口 4/1–6/16）
        june = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
        assert june.status_code == 200, june.text
        june_data = june.json()
        assert sorted(line['invoice_no'] for line in june_data['invoice_lines']) == [
            'OUT-0616', 'OUT-0617']
        june_segments = {segment['taxpayer_type']: segment for segment in june_data['segments']}
        assert set(june_segments) == {'general', 'small_scale'}

        general = {row['key']: row for row in june_segments['general']['checks']}
        assert general['sales']['period_start'] == '2026-06-17'
        assert general['sales']['period_end'] == '2026-06-30'
        assert general['sales']['status'] == 'ok'
        assert general['sales']['book_exact'] == '3000.00'
        assert general['sales']['declared_exact'] == '3000.00'
        assert [line['invoice_no'] for line in june_segments['general']['invoice_lines']] == ['OUT-0617']

        small = {row['key']: row for row in june_segments['small_scale']['checks']}
        assert small['sales']['period_start'] == '2026-04-01'
        assert small['sales']['period_end'] == '2026-06-16'
        assert small['sales']['book_exact'] == '1000.00'
        assert small['sales']['declared_exact'] == '1000.00'
        assert [line['invoice_no'] for line in june_segments['small_scale']['invoice_lines']] == ['OUT-0616']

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
        _post_invoice(client, no, itype, '100.00', '1.00',
                      issue_date=day, direction=direction)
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
    # #329 小规模销项核对基数只含专票票面税额（OUT-1 专票 1.00）；
    # 普票 OUT-2 的税额 1.00 可结转免税，不进基数（旧口径为 '2.00'）
    assert checks['output_vat']['book_exact'] == '1.00'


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
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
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
        # 切换月两段都进核对：小规模段（Q2）带 OUT-0616，一般段带 OUT-0620/IN-0620
        assert sorted(line['invoice_no'] for line in check_data['invoice_lines']) == [
            'IN-0620', 'OUT-0616', 'OUT-0620']
        general_segment = next(segment for segment in check_data['segments']
                               if segment['taxpayer_type'] == 'general')
        check_rows = {row['key']: row for row in general_segment['checks']}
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
               verification_status='pending',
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


def test_legacy_snapshot_special_split_is_also_dropped(client, db):
    """#329 旧口径快照即使写了专票拆分数也不参与核对：pop 防线必须覆盖新键。"""
    account_id = get_account_id()
    account = db.query(models.Account).filter(models.Account.id == account_id).one()
    record_type_change(db, account, "general",
                       effective_date=date(2026, 6, 17), basis="测试身份切换")
    db.add(models_finance.VATDeclaration(
        verification_status='pending',
        account_id=account_id, period="2026-Q2", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("1000.00"), output_tax_l1=Decimal("10.00"),
        output_tax_special_l1=Decimal("10.00"),
        input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("10.00"),
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30),
    ))
    db.commit()

    response = client.get('/api/tax/check', params={'period': '2026-05'}, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert any("旧口径" in warning for warning in data['warnings'])
    segment = next(s for s in data['segments'] if s['taxpayer_type'] == 'small_scale')
    output_vat = next(r for r in segment['checks'] if r['key'] == 'output_vat')
    assert output_vat['status'] == 'no_data'
    assert output_vat['declared'] is None


class TestReverseSwitchSegmentCheck:
    """#88 反向切换（一般→小规模）核对按身份段拆窗，一次返回两段，不静默丢发票。"""

    def test_both_segments_checked_no_invoice_dropped(self, client, db):
        _reverse_switch_identity(db)
        _out_invoice(db, "OUT-0610-GENERAL", date(2026, 6, 10),
                     Decimal("5000.00"), Decimal("0.06"))
        _out_invoice(db, "OUT-0620-SMALL", date(2026, 6, 20),
                     Decimal("1000.00"), Decimal("0.01"))

        response = client.get('/api/tax/check', params={'period': '2026-06'}, headers=headers())
        assert response.status_code == 200, response.text
        data = response.json()

        # 两张票都必须出现在合并明细里（不再静默丢掉一般段的 6% 发票）
        assert sorted(line['invoice_no'] for line in data['invoice_lines']) == [
            'OUT-0610-GENERAL', 'OUT-0620-SMALL']

        segments = {segment['taxpayer_type']: segment for segment in data['segments']}
        assert set(segments) == {'general', 'small_scale'}

        general = segments['general']
        assert general['period'] == '2026-06'
        assert general['is_quarter'] is False
        assert general['invoice_period_start'] == '2026-06-01'
        assert general['invoice_period_end'] == '2026-06-16'
        assert [line['invoice_no'] for line in general['invoice_lines']] == ['OUT-0610-GENERAL']
        general_checks = {row['key']: row for row in general['checks']}
        assert general_checks['sales']['book_exact'] == '5000.00'
        assert general_checks['sales']['taxpayer_type'] == 'general'
        # 窗口统一：该段账面侧与发票侧同一时间基准（6/1–6/16，不再整月）
        assert general_checks['income_tax']['period_start'] == '2026-06-01'
        assert general_checks['income_tax']['period_end'] == '2026-06-16'
        assert general_checks['unpaid_vat']['period_start'] == '2026-06-01'
        assert general_checks['unpaid_vat']['period_end'] == '2026-06-16'

        small = segments['small_scale']
        assert small['period'] == '2026-Q2'
        assert small['is_quarter'] is True
        assert small['invoice_period_start'] == '2026-06-17'
        assert small['invoice_period_end'] == '2026-06-30'
        assert [line['invoice_no'] for line in small['invoice_lines']] == ['OUT-0620-SMALL']
        small_checks = {row['key']: row for row in small['checks']}
        assert small_checks['sales']['book_exact'] == '1000.00'
        assert small_checks['sales']['taxpayer_type'] == 'small_scale'
        assert small_checks['income_tax']['period_start'] == '2026-06-17'
        assert small_checks['income_tax']['period_end'] == '2026-06-30'

        # declaration_status 也覆盖两段（与 #82 两段口径对齐）
        status_periods = {row['period'] for row in data['declaration_status']}
        assert '2026-06' in status_periods
        assert '2026-Q2' in status_periods

        # 合并 checks 至少包含两段各自的 sales 行，且带 taxpayer_type
        sales_rows = [row for row in data['checks'] if row['key'] == 'sales']
        assert {row['taxpayer_type'] for row in sales_rows} == {'general', 'small_scale'}

        # 判据 2：两张票都进各自段窗口，没有落空窗口的孤儿发票 → 不应有漏核提示
        assert not any("未纳入核对" in warning for warning in data['warnings'])


class TestReverseSwitchCoverageGuard:
    """#88 判据 2：落不进任何身份段窗口的应计入发票必须被点名，不得悄悄少算。"""

    def test_invoice_outside_all_windows_is_flagged(self, client, db):
        """护栏逻辑直测：构造「没有任何段」的极端状态，验证护栏会点名。

        这是私有方法直测（`_assert_invoices_covered` 带下划线）：
        它由 `execute()` 第 73 行调用，正常情况下 built 不会是空列表——
        本用例手工构造 `built=[]` 来测「段窗口解析异常」这个边界，
        公开入口触发不到，所以只能直测。
        接缝级保护见下面 test_execute_flags_orphan_invoice_via_public_entry。
        """
        from engine_tax_check import TaxCheckEngine
        from helpers import get_account_id
        from utils.period import parse_period
        from datetime import timedelta

        _reverse_switch_identity(db)
        _out_invoice(db, "OUT-0610-ORPHAN", date(2026, 6, 10),
                     Decimal("5000.00"), Decimal("0.06"))

        engine = TaxCheckEngine(db, get_account_id())
        start_dt, end_dt = parse_period("2026-06")
        month_end_excl = end_dt + timedelta(seconds=1)
        # 模拟段窗口解析异常：没有任何段覆盖该发票 → 护栏必须点名，不能静默少算
        engine.warnings = []
        engine._assert_invoices_covered(start_dt, month_end_excl, built=[])
        assert any("OUT-0610-ORPHAN" in warning and "未纳入核对" in warning
                   for warning in engine.warnings)


def test_month_end_close_rejects_removed_taxpayer_type_argument():
    """#88 死参数清理：月结 taxpayer_type 不再被消费，显式拒绝而非无声忽略。"""
    from mcp_server import tools
    from errors import BusinessError

    with pytest.raises(BusinessError) as failure:
        tools.TOOL_HANDLERS['month_end_close']({'period': '2026-06', 'taxpayer_type': 'general'})
    assert failure.value.code.value == 'VALIDATION_ERROR'


# ── #329 销项税核对按纳税人资格分流 ──

def _post_invoice(client, invoice_no, invoice_type, amount, tax, rate='0.01',
                  issue_date='2026-09-05', direction='out'):
    from factories import api_create_customer, api_create_product, api_create_supplier
    product_id, _ = api_create_product(client, headers(), track_inventory=False)
    partner_id, _ = (api_create_customer if direction == 'out' else api_create_supplier)(
        client, headers(), name='虚构核对对方')
    payload = {
        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': direction, 'invoice_type': invoice_type,
        'tax_rate': rate, 'amount_without_tax': amount, 'tax_amount': tax,
        'amount_with_tax': str(Decimal(amount) + Decimal(tax)),
        'counterparty_name': '虚构核对对方', 'partner_id': partner_id,
        'business_date': issue_date, 'payment_method': 'company',
        'issue_date': f'{issue_date}T00:00:00'}
    if direction == 'in':
        payload['purpose'] = 'resale'
    response = client.post('/api/invoices', json=add_order_action(payload, product_id=product_id),
                           headers=headers())
    assert response.status_code == 200, response.text


def _no_invoice_sale(client):
    """无票销售 fixture（照 test_no_invoice_sale.py 先例）：无票采购入库 → 客户 → 录入销售 → 关联实收。

    含税成交 505，小规模按 1% 价税分离 → 不含税 500.00、销项税 5.00。
    """
    from factories import api_create_customer, api_create_product, api_create_supplier
    supplier_id, _ = api_create_supplier(client, headers())
    product_id, _ = api_create_product(client, headers())
    stocked = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-09-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00"}],
        "idempotency_key": "seed-329-output-vat",
        "evidence": "手写收据 2026-09-01，供货人签字",
    }, headers=headers())
    assert stocked.status_code == 200, stocked.text
    customer_id, _ = api_create_customer(client, headers())
    sold = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-09-05",
        "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 1,
                   "gross_unit_price": "505.00"}],
        "idempotency_key": "no-invoice-sale-329",
        "evidence": "客户签收单 2026-09-05",
    }, headers=headers())
    assert sold.status_code == 200, sold.text
    sale = sold.json()["data"]
    assert sale["payment_status"] == "unpaid"
    assert Decimal(str(sale["tax_amount"])) == Decimal("5.00")

    # 创建销售只登记应收；原场景的 505 元实收另行关联同一张销售单。
    bank = client.post("/api/bank-accounts", json={
        "bank_name": "虚构核对收款户", "account_number": "00000000000329", "balance": 0,
    }, headers=headers())
    assert bank.status_code == 200, bank.text
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale["sale_id"], "amount": "505.00",
        "receipt_date": "2026-09-05", "receipt_method": "company",
        "bank_account_id": bank.json()["id"], "description": "微信收款截图 2026-09-05",
    }, headers=headers())
    assert receipt.status_code == 200, receipt.text
    return sale["sale_id"]


def test_small_scale_output_vat_checks_special_invoices_only(client, db):
    """#329 小规模销项核对只认专票票面税额：普票与无票销售不进基数。

    专票税 1.00 + 普票税 1.00 + 无票销售税 5.00：若回落总数账面侧会是 7.00，
    分流后核对基数 == 1.00；申报侧取 DeclareVAT 固化的 output_tax_special_l1，
    与发票侧同源，该项通过且说明文字写明仅专票。
    """
    _post_invoice(client, "OUT-SP-Q3", 'special', '100.00', '1.00')
    _post_invoice(client, "OUT-OD-Q3", 'ordinary', '100.00', '1.00')
    sale_id = _no_invoice_sale(client)
    assert db.get(models.SaleOrder, sale_id).payment_status == "paid"

    declared = client.post("/api/tax/declare?force=true", json={
        "period": "2026-Q3", "taxpayer_type": "small_scale"}, headers=headers())
    assert declared.status_code in (200, 201), declared.text

    row = db.query(models_finance.VATDeclaration).filter(
        models_finance.VATDeclaration.period == "2026-Q3").one()
    assert row.output_tax_special_l1 == Decimal("1.00")
    assert row.output_tax_l1 == Decimal("7.00")  # 快照总数列仍含普票与无票销售

    response = client.get('/api/tax/check', params={'period': '2026-09'},
                          headers=headers())
    assert response.status_code == 200, response.text
    segment = next(s for s in response.json()['segments']
                   if s['taxpayer_type'] == 'small_scale')
    checks = {r['key']: r for r in segment['checks']}
    output_vat = checks['output_vat']
    assert output_vat['book_exact'] == '1.00', "普票税额与无票销售税额不得进小规模核对基数"
    assert output_vat['declared_exact'] == '1.00'
    assert output_vat['passed'] is True
    assert '仅专票' in output_vat['basis']
    # 销售额核对不受分流影响：仍核不含税收入合计（100+100+500）
    assert checks['sales']['book_exact'] == '700.00'


def test_small_scale_manual_output_vat_single_field_is_consumed(client, db):
    """D-07 回归：小规模手工核对填 output_vat 必须被消费，不得因键名分叉显示数据缺失。

    修复前引擎只读 output_vat_special，页面填 output_vat 永远 no_data；
    现在两种身份共用 output_vat，专票票面税额 1.00 填 1.00 即核对通过。
    """
    _post_invoice(client, "OUT-SP-D07", 'special', '100.00', '1.00')

    response = client.get('/api/tax/check', params={
        'period': '2026-09', 'output_vat': '1.00'}, headers=headers())
    assert response.status_code == 200, response.text
    segment = next(s for s in response.json()['segments']
                   if s['taxpayer_type'] == 'small_scale')
    output_vat = next(r for r in segment['checks'] if r['key'] == 'output_vat')
    assert output_vat['declared_exact'] == '1.00'
    assert output_vat['status'] == 'ok', "页面填写 output_vat 不得再回落成数据缺失"


def test_output_vat_special_alias_is_rejected(client):
    """D-07：口径收敛为单字段后，旧别名 output_vat_special 显式拒绝，不再静默忽略。"""
    response = client.get('/api/tax/check', params={
        'period': '2026-09', 'output_vat_special': '1.00'}, headers=headers())
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'TAX_CHECK_PARAMETERS_INVALID'


def test_small_scale_output_vat_includes_3pct_special_bucket(client, db):
    """#329 验收补充：3% 专票（放弃减税）票面税额同属小规模核对基数。

    1% 专票税 1.00 + 3% 专票税 3.00：若漏掉 special_tax_3pct，账面侧会是 1.00，
    正确基数是两桶合计 4.00；申报侧快照与账面侧同源，核对通过。
    """
    _post_invoice(client, "OUT-SP1-Q3", 'special', '100.00', '1.00', rate='0.01')
    _post_invoice(client, "OUT-SP3-Q3", 'special', '100.00', '3.00', rate='0.03')

    declared = client.post("/api/tax/declare?force=true", json={
        "period": "2026-Q3", "taxpayer_type": "small_scale"}, headers=headers())
    assert declared.status_code in (200, 201), declared.text

    row = db.query(models_finance.VATDeclaration).filter(
        models_finance.VATDeclaration.period == "2026-Q3").one()
    assert row.output_tax_special_l1 == Decimal("4.00")

    response = client.get('/api/tax/check', params={'period': '2026-09'},
                          headers=headers())
    assert response.status_code == 200, response.text
    segment = next(s for s in response.json()['segments']
                   if s['taxpayer_type'] == 'small_scale')
    checks = {r['key']: r for r in segment['checks']}
    output_vat = checks['output_vat']
    assert output_vat['book_exact'] == '4.00', "3% 专票票面税额不得漏出核对基数"
    assert output_vat['declared_exact'] == '4.00'
    assert output_vat['passed'] is True


def test_legacy_snapshot_without_special_split_is_no_data(client, db):
    """#329 存量快照没有专票拆分数：output_vat 项显式缺口 no_data，不回落总数、不猜 0。"""
    db.add(models_finance.VATDeclaration(
        verification_status='pending',
        account_id=1, period="2026-Q2", taxpayer_type="small_scale",
        total_revenue_l1=Decimal("1000.00"), output_tax_l1=Decimal("10.00"),
        input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("10.00"),
        carry_forward_l1=Decimal("0.00"),
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30),
        snapshot_at=datetime(2026, 7, 1, 9, 0),
    ))
    db.commit()

    response = client.get('/api/tax/check', params={'period': '2026-05'},
                          headers=headers())
    assert response.status_code == 200, response.text
    segment = next(s for s in response.json()['segments']
                   if s['taxpayer_type'] == 'small_scale')
    checks = {r['key']: r for r in segment['checks']}
    output_vat = checks['output_vat']
    assert output_vat['status'] == 'no_data'
    assert output_vat['declared'] is None
    assert output_vat['declared_exact'] is None
    assert output_vat['diff'] is None
    # 其余核对项照常跑：销售额有申报对照值，不得跟着缺口一起消失
    assert checks['sales']['declared'] is not None
    assert checks['sales']['status'] != 'no_data'


def test_general_output_vat_unchanged_by_split(client, db):
    """#329 一般纳税人分流回归：普票与专票票面税额都进基数，行为与分流前一致。"""
    _switch_identity(db)
    _out_invoice(db, "OUT-OD-G", date(2026, 6, 20), Decimal("3000.00"), Decimal("0.06"))
    tax = (Decimal("1000.00") * Decimal("0.06")).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no="OUT-SP-G", direction="out",
        invoice_type="special", tax_rate_l1=Decimal("0.06"),
        amount_without_tax_l1=Decimal("1000.00"), tax_amount_l1=tax,
        amount_with_tax_l1=Decimal("1060.00"),
        issue_date_l1=datetime.combine(date(2026, 6, 21), datetime.min.time()),
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
    ))
    db.commit()

    declared = client.post("/api/tax/declare?force=true", json={
        "period": "2026-06", "taxpayer_type": "general"}, headers=headers())
    assert declared.status_code in (200, 201), declared.text

    row = db.query(models_finance.VATDeclaration).filter(
        models_finance.VATDeclaration.period == "2026-06").one()
    assert row.output_tax_special_l1 is None, "一般纳税人快照不得写专票拆分数"
    assert row.output_tax_l1 == Decimal("240.00")  # 普票 180.00 + 专票 60.00

    response = client.get('/api/tax/check', params={'period': '2026-06'},
                          headers=headers())
    assert response.status_code == 200, response.text
    segment = next(s for s in response.json()['segments']
                   if s['taxpayer_type'] == 'general')
    checks = {r['key']: r for r in segment['checks']}
    output_vat = checks['output_vat']
    assert output_vat['book_exact'] == '240.00', "一般纳税人基数仍含普票票面税额"
    assert output_vat['declared_exact'] == '240.00'
    assert output_vat['passed'] is True
    assert '仅专票' not in output_vat['basis']

def test_execute_flags_orphan_invoice_via_public_entry(client, db, monkeypatch):
    """接缝级：身份段解析异常时，execute() 公开入口必须点名未覆盖发票。

    上面那条直测 `_assert_invoices_covered`，方法改名即红；
    这条走 `TaxCheckEngine.execute`，注入“没有任何身份段”的异常状态，
    钉的是「核对接口不静默少算」这个业务事实。
    """
    import engine_tax_check
    from engine_tax_check import TaxCheckEngine
    from helpers import get_account_id

    _reverse_switch_identity(db)
    _out_invoice(db, "OUT-ORPHAN-PUBLIC", date(2026, 6, 10),
                 Decimal("5000.00"), Decimal("0.06"))
    monkeypatch.setattr(engine_tax_check, "declaration_periods_for_window",
                        lambda *args, **kwargs: [])

    engine = TaxCheckEngine(db, get_account_id())
    result = engine.execute("2026-06")

    # 公开入口必须点名具体孤儿发票与日期，且不能把它伪装成已覆盖明细。
    warnings = result["warnings"]
    assert any(
        "OUT-ORPHAN-PUBLIC" in warning and "2026-06-10" in warning
        and "未纳入核对" in warning
        for warning in warnings
    ), warnings
    assert all(line["invoice_no"] != "OUT-ORPHAN-PUBLIC"
               for line in result["invoice_lines"])

class TestIndividualFilingCycle:
    """合成账本走真实 HTTP；配置、报表、申报、凭证、关期必须同一周期。"""

    @staticmethod
    def _account(client, cycle, suffix):
        code = f"VAT-CYCLE-{suffix}-{uuid.uuid4().hex[:8]}"
        res = client.post("/api/accounts", headers=make_headers("user"), json={
            "name": "合成周期验收", "code": code, "type": "individual_business",
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
            "vat_filing_cycle": cycle, "income_tax_method": "audit",
            "initial_effective_date": "2024-01-01",
        })
        assert res.status_code == 200, res.text
        assert res.json()["vat_filing_cycle"] == cycle
        return res.json()["id"], code

    @staticmethod
    def _sale(client, aid, gross, month=4):
        headers = make_headers(account_id=aid)

        def post(path, body):
            res = client.post("/api" + path, headers=headers, json=body)
            assert res.status_code == 200, res.text
            return res.json()
        buyer = get_entity_id(post("/customers", {"name": f"合成客户{month}", "confirm_duplicate_name": False}))
        supplier = get_entity_id(post("/suppliers", {"name": f"合成供应商{month}", "confirm_duplicate_name": False}))
        product = get_entity_id(post("/products", {
            "name": f"合成商品{month}", "sku": f"VAT-CYCLE-{month}", "unit": "批",
            "category": "测试", "track_inventory": True, "initial_stock": 0,
            "min_stock": 0, "purchase_price": 100, "sale_price": 100,
        }))
        post("/purchases/no-invoice", {
            "supplier_id": supplier, "business_date": f"2026-{month:02}-02",
            "payment_method": "company", "payment_status": "unpaid",
            "purpose": "resale", "evidence": "合成签收",
            "idempotency_key": f"VAT-CYCLE-P{month}",
            "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00"}],
        })
        post("/sales/no-invoice", {
            "customer_id": buyer, "business_date": f"2026-{month:02}-03",
            "payment_status": "unpaid", "idempotency_key": f"VAT-CYCLE-S{month}",
            "items": [{"product_id": product, "quantity": 1, "gross_unit_price": gross}],
        })

    @staticmethod
    def _get(client, aid, path, **params):
        res = client.get("/api" + path, headers=make_headers(account_id=aid), params=params)
        assert res.status_code == 200, res.text
        return res.json()

    @staticmethod
    def _post(client, aid, path, expected=200, **body):
        res = client.post("/api" + path, headers=make_headers(account_id=aid), json=body)
        assert res.status_code == expected, res.text
        return res.json()

    @staticmethod
    def _vat_balance(db, code):
        from sqlalchemy import func
        db.expire_all()
        lid = db.query(models_finance.Ledger).filter_by(code=code).one().id
        lines = db.query(
            func.sum(models_finance.AccountMoveLine.credit_l2 - models_finance.AccountMoveLine.debit_l2),
        ).join(models_finance.AccountMove,
               models_finance.AccountMove.id == models_finance.AccountMoveLine.move_id
        ).join(models_finance.LedgerAccount,
               models_finance.LedgerAccount.id == models_finance.AccountMoveLine.ledger_account_id
        ).filter(models_finance.AccountMove.ledger_id == lid,
                 models_finance.LedgerAccount.code == "222103").scalar()
        return Decimal(lines or 0)

    @pytest.mark.parametrize("cycle,vat,filing", [
        ("monthly", Decimal("1200"), "2026-04"),
        ("quarterly", Decimal("0"), "2026-Q2"),
    ])
    def test_2026_vat_cycle_real_close(self, client, db, cycle, vat, filing):
        aid, code = self._account(client, cycle, "main")
        self._sale(client, aid, "121200.00")
        assert self._vat_balance(db, code) == Decimal("1200")
        monthly = self._get(client, aid, "/tax-report/monthly", year=2026, month=4)
        quarter = self._get(client, aid, "/tax-report", year=2026, quarter=2)
        assert Decimal(monthly["output_total"]) == Decimal("120000")
        assert Decimal(monthly["tax_payable"]) == vat
        assert Decimal(quarter["tax_payable"]) == vat
        status = self._get(client, aid, "/tax/declaration-status", period="2026-04", tax_type="vat")
        assert [row["period"] for row in status] == [filing]
        expected_end = "2026-04-30" if cycle == "monthly" else "2026-06-30"
        assert status[0]["period_start"] == "2026-04-01"
        assert status[0]["period_end"] == expected_end
        bad_period = "2026-Q2" if cycle == "monthly" else "2026-04"
        bad = self._post(client, aid, "/tax/declare", 422, period=bad_period, taxpayer_type="small_scale")
        assert bad["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"
        declaration = self._post(client, aid, "/tax/declare",
                                 period=filing, taxpayer_type="small_scale")["data"]
        assert Decimal(str(declaration["vat_payable_l1"])) == vat
        assert declaration["period_start"] == "2026-04-01"
        assert declaration["period_end"] == expected_end
        for period in ("2026-04", "2026-05", "2026-06"):
            closed = self._post(client, aid, "/finance/month-close", period=period, require_confirm=True)
            assert closed["closed_state"]["closed"]
        assert self._vat_balance(db, code) == vat
        snapshot = db.query(models_finance.VATDeclaration).filter_by(account_id=aid).one()
        assert snapshot.period == filing
        assert snapshot.vat_payable_l1 == vat

    def test_monthly_exemption_reverse_and_reclose(self, client, db):
        aid, code = self._account(client, "monthly", "reopen")
        self._sale(client, aid, "90900.00")
        assert self._vat_balance(db, code) == Decimal("900")
        self._post(client, aid, "/finance/month-close", period="2026-04", require_confirm=True)
        assert self._vat_balance(db, code) == 0
        self._post(client, aid, "/finance/month-close/reopen", period="2026-04", reason="合成反月结验证")
        assert self._vat_balance(db, code) == Decimal("900")
        self._post(client, aid, "/finance/month-close", period="2026-04", require_confirm=True)
        assert self._vat_balance(db, code) == 0

    def test_monthly_preserves_conflicting_legacy_snapshot(self, client, db):
        aid, _ = self._account(client, "monthly", "legacy")
        row = models_finance.VATDeclaration(
            account_id=aid, taxpayer_type="small_scale", period="2026-Q2",
            period_start=date(2026, 4, 1), period_end=date(2026, 6, 30),
            vat_payable_l1=Decimal("0"), declared_vat_l1=Decimal("0"),
            total_revenue_l1=Decimal("120000"), source_evidence="合成旧季度申报证据",
            verification_status="verified",
        )
        db.add(row)
        db.commit()
        old_id = row.id
        status = self._get(client, aid, "/tax/declaration-status", period="2026-04", tax_type="vat")
        assert [item["period"] for item in status] == ["2026-04"]
        assert status[0]["status"] == "缺项待核"
        assert status[0]["cycle_conflict_periods"] == ["2026-Q2"]
        assert status[0]["declared_amount"] is None
        old = self._get(client, aid, "/tax/declarations")
        assert old[0]["period"] == "2026-Q2"
        assert old[0]["legacy_period"] is True
        rejected = self._post(client, aid, "/tax/declare", 422, period="2026-04")
        assert rejected["error"]["code"] == "VALIDATION_ERROR"
        current = db.query(models_finance.VATDeclaration).filter_by(account_id=aid).one()
        assert current.id == old_id
        assert current.source_evidence == "合成旧季度申报证据"
        assert current.period == "2026-Q2"

    def test_cycle_settings_do_not_erase_history(self, client, db):
        aid, _ = self._account(client, "monthly", "change")
        headers = make_headers(account_id=aid)
        updated = client.put(f"/api/accounts/{aid}", headers=headers, json={
            "name": "合成空账", "vat_filing_cycle": "quarterly"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["vat_filing_cycle"] == "quarterly"
        self._sale(client, aid, "90900.00")
        rejected = client.put(f"/api/accounts/{aid}", headers=headers, json={
            "name": "不应覆盖", "vat_filing_cycle": "monthly"})
        assert rejected.status_code == 422, rejected.text
        db.expire_all()
        assert db.get(models.Account, aid).vat_filing_cycle_l3 == "quarterly"
        assert db.get(models.Account, aid).name == "合成空账"

    def test_monthly_cycle_q2_is_sum_not_quarter_exemption_and_mcp(
            self, client, db, authenticated_cash_mcp):
        from mcp_server import resources, tools
        aid, _ = self._account(client, "monthly", "quarter-sum")
        self._sale(client, aid, "121200.00", 4)
        self._sale(client, aid, "90900.00", 5)
        self._sale(client, aid, "90900.00", 6)
        quarter = self._get(client, aid, "/tax-report", year=2026, quarter=2)
        assert Decimal(quarter["output_total"]) == Decimal("300000")
        assert Decimal(quarter["tax_payable"]) == Decimal("1200")
        status = self._get(client, aid, "/tax/declaration-status", period="2026-Q2", tax_type="vat")
        assert [row["period"] for row in status] == ["2026-04", "2026-05", "2026-06"]
        guide = self._get(client, aid, "/accounting-guide", year=2026, quarter=2)
        assert guide["module_2_vat"]["filing_cycle"] == "monthly"
        assert guide["module_2_vat"]["vat_payable_l1"] == 1200
        assert guide["module_2_vat"]["ordinary_exempt"] is False

        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account(discovered_test_selection(tools, {"account_id": aid, "instance_id": identity["instance_id"]}))
        res = resources.read_resource("accounting://policy/vat/applicable?period=2026-04")
        assert res["filing_cycle"] == "monthly"
        assert res["filing_period_revenue"] == 120000
        assert res["filing_period_vat_payable"] == 1200
        assert res["exempt_threshold"] == 100000
        assert res["ordinary_exempt"] is False
        assert res["quarterly_revenue"] is None
        snapshot = self._post(client, aid, "/tax/declare", period="2026-04",
                              declared_vat_l1="1200")["data"]
        assert snapshot["vat_payable_l1"] == 1200
        sugg = tools._calc_surcharge_suggested(db, aid, "2026-04")
        assert sugg["filing_cycle"] == "monthly"
        assert sugg["filing_period_revenue"] == 120000
        assert sugg["edu_exempt"] is False
        assert sugg["edu_exempt_threshold"] == 100000
        # 城区 7%、教育 3%、地方 2%，现账本六税两费减半。
        profile = db.get(models.Account, aid)
        halving = Decimal("0.5") if profile.surcharge_halved_l3 else Decimal("1")
        assert Decimal(str(sugg["urban"])) == Decimal("84") * halving
        assert Decimal(str(sugg["edu"])) == Decimal("36") * halving
        assert Decimal(str(sugg["local_edu"])) == Decimal("24") * halving

    def test_quarterly_monthly_view_uses_the_quarter_threshold(self, client):
        aid, _ = self._account(client, "quarterly", "quarter-allocation")
        self._sale(client, aid, "121200.00", 4)
        self._sale(client, aid, "90900.00", 5)
        self._sale(client, aid, "90900.00", 6)
        quarter = self._get(client, aid, "/tax-report", year=2026, quarter=2)
        month = self._get(client, aid, "/tax-report/monthly", year=2026, month=4)
        assert Decimal(quarter["tax_payable"]) == Decimal("3000")
        assert Decimal(month["tax_payable"]) == Decimal("1200")
        assert Decimal(month["output_total"]) == Decimal("120000")
        assert "完整申报季" in month["tax_payable_basis"]

    def test_legacy_closed_month_not_silently_redeclared(self, client, db):
        aid, code = self._account(client, "quarterly", "legacy-closed")
        self._sale(client, aid, "90900.00")
        self._post(client, aid, "/finance/month-close", period="2026-04", require_confirm=True)
        assert self._vat_balance(db, code) == Decimal("900")
        # Synthetic legacy fixture: before this change the settings allowed monthly without
        # effect, even after closing. This creates only the historical inconsistent state.
        db.get(models.Account, aid).vat_filing_cycle_l3 = "monthly"
        db.commit()
        rejected = self._post(client, aid, "/tax/declare", 422, period="2026-04")
        assert rejected["error"]["code"] == "VALIDATION_ERROR"
        assert db.query(models_finance.VATDeclaration).filter_by(account_id=aid).count() == 0
        assert self._vat_balance(db, code) == Decimal("900")
        preview = self._get(client, aid, "/finance/month-close/preview", period="2026-04")
        assert not preview["can_close"]
        assert any(row["source"] == "services.vat_periods.check_monthly_exemption_history"
                   for row in preview["blockers"])
