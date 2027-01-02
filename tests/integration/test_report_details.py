"""通过公开报表入口验证期间与分类明细。"""
from datetime import date, datetime
from decimal import Decimal

from test_support.ledger_binding import discovered_test_selection
from helpers import make_headers, get_account_id
from operation_result import EntityType
from tests.helpers import headers
from factories import api_create_product, api_create_supplier, ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move
from account_codes import PRODUCTION_COST
from models_finance import Ledger
import pytest




def test_month_first_day_expense_is_included_in_quarter_and_year_to_date(client):
    for day, amount in [('2026-06-01', '40.00'), ('2026-07-01', '123.45')]:
        response = client.post('/api/expenses', json={
            "functional_category": '管理费用','category': '房租', 'amount': amount,
            'expense_date': day, 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
        assert response.status_code == 200, response.text
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers())
    assert response.status_code == 200, response.text
    report = response.json()
    assert report['period_start'] == '2026-07-01'
    assert report['period_end'] == '2026-09-30'
    expense = next(row for row in report['income_statement'] if row['line_no'] == 14)
    assert expense['period_amount'] == 123.45
    assert expense['cumulative_amount'] == 163.45
    profit = next(row for row in report['income_statement'] if row['line_no'] == 30)
    assert profit['period_amount'] == -123.45
    assert profit['cumulative_amount'] == -163.45


def purchase_stock(client, name, purpose, amount):
    product_id, _ = api_create_product(client, headers(), name=name)
    supplier_id, _ = api_create_supplier(client, headers(), name=name + '供应商')
    uploaded = client.post('/api/intakes/upload', files={'file': (name + '.pdf', b'%PDF-' + name.encode(), 'application/pdf')}, headers=headers())
    assert uploaded.status_code == 200, uploaded.text
    intake_id = uploaded.json()['id']
    draft = client.patch(f'/api/intakes/{intake_id}', json={
"certification_status": 'n_a', "is_red_invoice": False,'invoice_no': name, 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': name + '供应商', 'issue_date': '2026-10-02', 'tax_rate': '0',
        'amount_with_tax': amount, 'tax_amount': '0'}, headers=headers())
    assert draft.status_code == 200, draft.text
    base = f'/api/intakes/{intake_id}/business'
    facts = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'purchase', 'purpose': purpose, 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id, 'amount_with_tax': amount, 'tax_amount': '0',
        'input_tax_deducted': False, 'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': amount, 'tax_rate': '0'}],
        'settlement': 'unpaid'}}, headers=headers())
    assert facts.status_code == 200, facts.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
    assert result.status_code == 200, result.text
    assert result.json()['status'] == 'executed', result.text


def _create_confirmed_bank_entry(db, bank_id, kind, amount, day, item_code):
    from engine_bank import BankEngine
    from enums import FlowBusinessKind
    from finance_integration import post_bank_fee_journal

    direction = 'inflow' if kind == 'interest_income' else 'outflow'
    tx = BankEngine(db, 1).record_transaction(
        bank_account_id=bank_id,
        transaction_type=direction,
        amount=Decimal(amount),
        transaction_date=datetime.strptime(day, '%Y-%m-%d'),
        description=kind,
        business_kind=FlowBusinessKind.BANK_FEE_INTEREST,
        cash_flow_item_code=item_code,
    )
    post_bank_fee_journal(db, 1, Decimal(amount), 'in' if direction == 'inflow' else 'out',
                          day, EntityType.BANK_ENTRY.value, tx.id)
    db.commit()


def test_confirmed_inventory_classes_and_bank_interest_are_not_fixed_zero(client, db):
    purchase_stock(client, '虚构维修材料', 'materials', '50.25')
    purchase_stock(client, '虚构转售设备', 'resale', '120.75')
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'REPORT-DETAIL'}, headers=headers())
    assert bank.status_code == 200, bank.text
    for day, kind, amount in [('2026-04-21', 'interest_income', '1.00'), ('2026-09-21', 'interest_income', '4.34'), ('2026-09-21', 'bank_fee', '2.11')]:
        _create_confirmed_bank_entry(db, bank.json()['id'], kind, amount, day,
                                     'CF06' if kind == 'bank_fee' else 'CF02')
    response = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assets = {row['line_no']: row for row in data['balance_sheet']}
    assert assets[9]['end_amount'] == 171.00
    assert assets[10]['end_amount'] == 50.25
    assert assets[12]['end_amount'] == 120.75
    assert assets[10]['end_sources']
    assert assets[12]['end_sources']
    assert assets[30]['end_amount'] == 174.23
    assert assets[51]['end_amount'] == 3.23
    assert assets[1]['start_amount'] == 0
    assert data['precheck']['ready'] is True, data['precheck']
    income = {row['line_no']: row for row in data['income_statement']}
    assert income[18]['period_amount'] == -2.23
    assert income[19]['period_amount'] == -4.34
    assert income[19]['cumulative_amount'] == -5.34
    assert income[19]['period_move_ids']


def test_report_without_accounting_ledger_has_missing_values_not_zero(client, db):
    from crud.base import create_account
    from finance_integration import get_existing_ledger

    # Only the separate synthetic history fixture may represent a legacy
    # account without GL. The real CreateAccount command now initializes GL.
    legacy = create_account(db, name='虚构历史未初始化公司', type='company',
        code='REPORT-NO-LEDGER', taxpayer_type='small_scale', urban_tax_rate_tier='city',
        initial_effective_date=date(2026, 1, 1))
    db.commit()
    aid = legacy.id
    assert get_existing_ledger(db, aid) is None
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'},
        headers=make_headers(operator='user', account_id=aid))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['precheck']['ready'] is False
    assert any(issue['code'] == 'ledger_missing' for issue in data['precheck']['issues'])
    assert data['balance_sheet'][0]['end_amount'] is None
    assert data['income_statement'][0]['period_amount'] is None
    db.expire_all()
    assert get_existing_ledger(db, aid) is None  # read cannot secretly initialize GL


def test_fresh_initialized_account_has_known_zero_reports(client, db):
    from finance_integration import get_existing_ledger

    created = client.post('/api/accounts', json={"type": "company", "taxpayer_type": "small_scale",
        "urban_tax_rate_tier": "city", "name": "虚构新建公司", "code": "REPORT-EMPTY-LEDGER",
        "initial_effective_date": "2026-01-01"}, headers=headers())
    assert created.status_code == 200, created.text
    aid = created.json()['id']
    assert get_existing_ledger(db, aid) is not None
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'},
        headers=make_headers(operator='user', account_id=aid))
    assert response.status_code == 200, response.text
    report = response.json()
    assert not any(issue['code'] == 'ledger_missing' for issue in report['precheck']['issues'])
    assert report['balance_sheet'][0]['end_amount'] == 0
    assert report['income_statement'][0]['period_amount'] == 0


def test_opening_inventory_without_breakdown_is_pending_instead_of_guessed_goods(client):
    opening = client.post('/api/opening-balances', json={
        "cash_balance": 0, "bank_balance": 0, "accounts_receivable": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-01-01',
        'inventory_value': '113.00', 'paid_in_capital': '113.00'}, headers=headers())
    assert opening.status_code == 200, opening.text
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assets = {row['line_no']: row for row in data['balance_sheet']}
    assert assets[9]['start_amount'] == 113.00
    assert assets[9]['end_amount'] == 113.00
    assert assets[12]['end_amount'] is None
    assert assets[12]['end_status'] == 'pending'
    # 第13行「周转材料」：本账套没有 1411 这个事实，呈现为留空 + not_applicable，
    # 不再写成 0.00 + known（上一轮「恒 0 属预期」的定性由 #248 更正）。
    assert assets[13]['end_amount'] is None
    assert assets[13]['start_amount'] is None
    assert assets[13]['end_status'] == 'not_applicable'
    assert assets[13]['start_status'] == 'not_applicable'
    assert '1411' in assets[13]['source']
    assert '不适用' in assets[13]['source']
    # 存货合计行的来源说明必须列明哪几行因不适用按 0 参与合计（勾稽口径）
    assert '第13行周转材料' in assets[9]['source']
    assert '按0计入' in assets[9]['source']
    # 下钻这一行：金额未知（不是 0），没有逐笔组成项，不把空档凑成已核对
    trace = _trace(client, _report_anchor(data), 'balance_sheet', 'BS-13', 'end_amount')
    assert trace['amount'] is None
    assert trace['coverage_status'] == 'unknown'
    assert any(item['code'] == 'amount_unknown' for item in trace['unknowns'])
    assert data['precheck']['ready'] is False
    assert any(issue['code'] == 'inventory_classification_missing' for issue in data['precheck']['issues'])


def test_year_opening_includes_opening_journal_but_not_first_day_business_or_duplicate_retained_profit(client):
    opening = client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "paid_in_capital": 0, "force": False,'date': '2026-01-01',
        'bank_balance': '100.00', 'retained_earnings': '100.00'}, headers=headers())
    assert opening.status_code == 200, opening.text
    expense = client.post('/api/expenses', json={
        "functional_category": '管理费用','category': '房租', 'amount': '12.34',
        'expense_date': '2026-01-01', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert expense.status_code == 200, expense.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'monthly', 'date': '2026-01-31'}, headers=headers())
    assert report.status_code == 200, report.text
    data = report.json()
    assets = {row['line_no']: row for row in data['balance_sheet']}
    assert assets[1]['start_amount'] == 100
    assert assets[33]['start_amount'] == 0
    assert assets[51]['start_amount'] == 100
    assert assets[51]['end_amount'] == 87.66
    assert data['precheck']['ready'] is True, data['precheck']


def test_assistant_reads_same_report_and_pending_issues_as_software(client, db, monkeypatch):
    from collections import defaultdict
    from instance_identity import get_runtime_identity
    from mcp_server import account_context, tools
    from routers import auth
    from test_support.auth import ensure_test_admin, login_test_mcp_host

    # Restore process environment and actual selection on exit, not an auth bypass.
    monkeypatch.delenv("INVENTORY_MCP_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    ensure_test_admin(db, account_id=get_account_id())
    login_test_mcp_host(client, get_runtime_identity()["instance_id"])
    identity = tools.get_connection_context({})['identity']
    tools.set_current_account(discovered_test_selection(tools, {'account_id': get_account_id(), 'instance_id': identity['instance_id']}))
    args = {'report_type': 'quarterly', 'date': '2026-09-30'}
    result = tools.TOOL_HANDLERS['get_financial_report'](args)
    response = client.get('/api/financial-reports/cwbb-xqykjzz', params=args, headers=headers())
    assert response.status_code == 200, response.text
    assert result == response.json()


def _given_historical_cash(db, day, amount, *, direction, category, item_code,
                           counter_code=None):
    """仅置入虚构的旧流水/凭证；不经过任何现金写入口或会计分录生成命令。"""
    import models
    from finance_integration import get_or_create_ledger_id
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount

    account_id = get_account_id()
    when = datetime.fromisoformat(day)
    amount = Decimal(amount)
    row = models.CashFlowTransaction(
        account_id=account_id, type=direction, amount_l1=amount,
        flow_category_l2=category, cash_flow_item_code_l2=item_code,
        transaction_date_l1=when, description='虚构历史流水，只读报表夹具',
        is_reversed=False,
    )
    db.add(row)
    db.flush()
    row_id = row.id
    if counter_code is not None:
        ledger = get_or_create_ledger_id(db, account_id)
        move = AccountMove(
            ledger_id=ledger, move_type=EntityType.CASH_FLOW.value,
            date_l1=when.date(), state="draft",
            source_type=EntityType.CASH_FLOW.value, source_id=row_id,
            amount_total_l2=amount, is_reversal=False,
        )
        db.add(move)
        db.flush()
        # 历史现金夹具明确是库存现金，不假冒是银行收付。
        debit_code, credit_code = ('1001', counter_code) if direction == 'inflow' else (counter_code, '1001')
        for code, debit, credit in ((debit_code, amount, Decimal('0')),
                                    (credit_code, Decimal('0'), amount)):
            account = db.query(LedgerAccount).filter_by(ledger_id=ledger, code=code).one()
            db.add(AccountMoveLine(move_id=move.id, ledger_account_id=account.id,
                                   debit_l2=debit, credit_l2=credit,
                                   amount_residual_l2=amount))
        db.flush()
        move.state = "posted"
    db.commit()
    return row_id


def test_formal_borrowings_advances_and_reserves_are_not_overwritten_by_zero(client, db):
    for code, amount, category, item in (
        ('2001', '100.01', 'financing', 'CF14'), ('2203', '20.02', 'operating', 'CF01'),
        ('3002', '30.03', 'financing', 'CF15'), ('3101', '40.04', 'financing', 'CF15'),
    ):
        _given_historical_cash(db, '2026-07-10', amount, direction='inflow',
                               category=category, item_code=item, counter_code=code)
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers()).json()
    rows = {row['line_no']: row for row in report['balance_sheet']}
    for line, amount in [(31, 100.01), (34, 20.02), (49, 30.03), (50, 40.04)]:
        assert rows[line]['end_amount'] == amount
        assert rows[line]['start_amount'] == 0
    assert rows[30]['end_amount'] == rows[53]['end_amount'] == 190.10
    cash = {row['line_no']: row for row in report['cash_flow_statement']}
    assert cash[14]['period_amount'] == 100.01
    assert cash[15]['period_amount'] == 70.07
    assert cash[1]['period_amount'] == 20.02


def test_unclassified_financial_expense_shows_pending_interest_instead_of_zero(client, db):
    _given_historical_cash(db, '2026-07-10', '12.34', direction='outflow',
                           category='operating', item_code='CF06', counter_code='6603')
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers())
    assert response.status_code == 200, response.text
    report = response.json()
    interest = next(row for row in report['income_statement'] if row['line_no'] == 19)
    assert interest['period_amount'] is None
    assert report['precheck']['ready'] is False
    assert any(issue['code'] == 'financial_classification_missing' for issue in report['precheck']['issues'])


@pytest.mark.parametrize('day', ['0001-01-01', '9999-12-31', '2026-02-30', '1790726400'])
def test_invalid_or_unrepresentable_report_period_is_a_structured_input_error(client, day):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': day}, headers=headers())
    assert response.status_code == 422, response.text[:100]
    assert response.json()['error']['code'] == 'REPORT_SELECTION_INVALID'


def test_cash_flow_period_opening_rolls_forward_pre_period_activity(client, db):
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'CF-OPENING'}, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-01-01', 'bank_balance': '100.00',
        'paid_in_capital': '100.00'}, headers=headers()).status_code == 200
    _create_confirmed_bank_entry(db, bank.json()['id'], 'interest_income', '50.00',
                                 '2026-06-21', 'CF02')
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    cash = {row['line_no']: row for row in report['cash_flow_statement']}
    assert cash[21]['period_amount'] == cash[22]['period_amount'] == 150.00
    assert cash[21]['cumulative_amount'] == 100.00
    assert cash[22]['cumulative_amount'] == 150.00


def test_company_fixed_asset_payment_is_investing_cash_flow(client):
    from tests.factories import complete_purchase
    intake_id, _ = complete_purchase(client, '虚构公司设备.pdf')
    bank = client.post('/api/bank-accounts', json={"balance": 0, 'bank_name': '虚构银行', 'account_number': 'ASSET-REPORT'}, headers=headers())
    assert bank.status_code == 200, bank.text
    assert client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,'date': '2026-01-01', 'bank_balance': '200.00',
        'paid_in_capital': '200.00'}, headers=headers()).status_code == 200
    base = f'/api/intakes/{intake_id}/business'
    facts = client.patch(base + '/facts', json={'expected_revision': 1, 'changes': {
        'business_kind': 'fixed_asset', 'purpose': 'self_use', 'asset_code': 'CF-ASSET', 'asset_name': '虚构设备',
        'asset_start_date': '2026-10-01', 'useful_life': 36, 'salvage_rate': '0.05', 'settlement': 'company',
        'bank_account_id': bank.json()['id']}}, headers=headers())
    assert facts.status_code == 200, facts.text
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview
    result = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=headers())
    assert result.status_code == 200, result.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    cash = {row['line_no']: row for row in report['cash_flow_statement']}
    assert cash[3]['period_amount'] == 0
    assert cash[12]['period_amount'] == 113.00


def test_historical_cash_flow_report_keeps_opposite_directions_signed(client, db):
    # 只读历史报表中的相反资金方向。既不退款，也不对旧流水做任何更正。
    _given_historical_cash(db, '2026-07-10', '20.00', direction='inflow',
                           category='operating', item_code='CF03', counter_code='1403')
    _given_historical_cash(db, '2026-07-10', '5.00', direction='outflow',
                           category='operating', item_code='CF01', counter_code='6001')
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    rows = {row['line_no']: row for row in report['cash_flow_statement']}
    assert rows[1]['period_amount'] == -5.00
    assert rows[3]['period_amount'] == -20.00
    assert rows[7]['period_amount'] == rows[20]['period_amount'] == 15.00


def test_explicit_expense_category_preserves_advertising_detail(client):
    result = client.post('/api/expenses', json={'category': '广告费', 'functional_category': '销售费用', 'amount': '33.21',
        'expense_date': '2026-07-10', 'payment_method': 'company', 'payment_status': 'unpaid'}, headers=headers())
    assert result.status_code == 200, result.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    rows = {row['line_no']: row for row in report['income_statement']}
    assert rows[11]['period_amount'] == rows[13]['period_amount'] == 33.21
    assert rows[12]['period_amount'] == 0


def test_unclassified_administrative_advance_does_not_claim_detail_is_zero(client):
    result = client.post('/api/personal-advances', json={'advancer_name': '虚构垫付人', 'amount': '50.00',
        'advance_date': '2026-07-10', 'debit_account_code': '6601'}, headers=headers())
    assert result.status_code == 200, result.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz', params={'report_type': 'quarterly',
        'date': '2026-09-30'}, headers=headers()).json()
    rows = {row['line_no']: row for row in report['income_statement']}
    assert rows[14]['period_amount'] == 50.00
    assert rows[16]['period_amount'] is None
    assert report['precheck']['ready'] is False


def test_cash_flow_transaction_list_accepts_date_range(client, db):
    """GET /api/cash-flows/transactions 的日期由 DateRange 解析成 datetime，不得再按字符串解析。"""
    inside = _given_historical_cash(db, '2026-07-10', '10.00', direction='inflow',
                                    category='operating', item_code='CF01')
    _given_historical_cash(db, '2026-06-30', '11.00', direction='inflow',
                           category='operating', item_code='CF01')
    response = client.get('/api/cash-flows/transactions',
        params={'start_date': '2026-07-01', 'end_date': '2026-07-31'}, headers=headers())
    assert response.status_code == 200, response.text
    assert response.json()['total'] == 1
    assert [item['id'] for item in response.json()['items']] == [inside]


def _report_anchor(report):
    return f"{report['report_type']}:{report['period_start']}:{report['period_end']}"


def _trace(client, anchor, statement, line, column):
    response = client.get('/api/report-trace', params={
        'anchor_key': anchor, 'statement': statement, 'line': line, 'column': column,
    }, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def _trace_total(trace):
    return sum((Decimal(item['amount']) for item in trace['components']), Decimal('0'))


def test_report_page_trace_returns_components_for_key_rows_and_unknown_for_no_key_rows(client, db):
    _given_historical_cash(db, '2026-09-10', '1000.00', direction='inflow',
                           category='operating', item_code='CF01', counter_code='6001')
    expense = client.post('/api/expenses', json={
        "functional_category": '管理费用',
        'category': '房租', 'amount': '200.00', 'expense_date': '2026-09-10',
        'payment_method': 'private_advance', 'payment_status': 'unpaid',
        'advancer_name': '虚构垫付人', 'advance_date': '2026-09-10',
    }, headers=headers())
    assert expense.status_code == 200, expense.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers()).json()
    anchor = _report_anchor(report)

    trace = _trace(client, anchor, 'income_statement', 'IS-1', 'period_amount')
    assert trace['amount'] == '1000.00'
    assert trace['components']
    assert trace['coverage_status'] == 'complete'
    assert trace['statement'] == 'income_statement'
    assert trace['line']['row'] == 1
    assert _trace_total(trace) + Decimal(trace['unexplained_balance']) == Decimal(trace['amount'])

    no_key = _trace(client, anchor, 'balance_sheet', 'BS-2', 'end_amount')
    assert no_key['components'] == []
    assert no_key['coverage_status'] == 'unknown'
    assert any(item['code'] == 'no_data_keys' for item in no_key['unknowns'])

    zero_row = _trace(client, anchor, 'balance_sheet', 'BS-4', 'end_amount')
    assert zero_row['amount'] == '0.00'
    assert zero_row['components'] == []
    assert zero_row['coverage_status'] == 'unknown'
    assert any(item['code'] == 'no_components' for item in zero_row['unknowns'])


def test_trace_params_from_fill_list_match_direct_trace(client, db):
    _given_historical_cash(db, '2026-09-11', '888.00', direction='inflow',
                           category='operating', item_code='CF01', counter_code='6001')
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers()).json()
    anchor = _report_anchor(report)
    fill = client.get('/api/report-fill-list', params={'anchor_key': anchor},
                      headers=headers()).json()
    row = next(item for item in fill['rows']
               if item['line_code'] == 'IS-1' and item['column'] == 'period_amount')
    direct = _trace(client, anchor, row['trace']['statement'], row['trace']['line'],
                    row['trace']['column'])
    assert direct['amount'] == row['suggested_value']
    assert [item['id'] for item in direct['warnings']] == row['warning_ids']
    assert {item['id'] for item in direct['rules']} == \
        {item['id'] for item in _trace(client, anchor, 'income_statement', 'IS-1',
                                       'period_amount')['rules']}


def test_cash_flow_trace_uses_bank_and_cash_transaction_sources(client, db):
    bank = client.post('/api/bank-accounts', json={
        "balance": 0,
        'bank_name': '虚构银行', 'account_number': 'TRACE-32-CF',
    }, headers=headers())
    assert bank.status_code == 200, bank.text
    _create_confirmed_bank_entry(db, bank.json()['id'], 'interest_income', '50.00',
                                 '2026-09-12', 'CF02')
    _given_historical_cash(db, '2026-09-13', '100.00', direction='inflow',
                           category='operating', item_code='CF01', counter_code='6001')
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
        params={'report_type': 'quarterly', 'date': '2026-09-30'}, headers=headers()).json()
    anchor = _report_anchor(report)

    cash_trace = _trace(client, anchor, 'cash_flow_statement', 'CF-1', 'period_amount')
    assert cash_trace['amount'] == '100.00'
    # #210：流水来源类型取 EntityType 成员，cash_txn/bank_txn 这类第三种写法已退出词汇表
    assert {source['source_type'] for item in cash_trace['components']
            for source in item['sources']} == {EntityType.CASH_FLOW.value}

    bank_trace = _trace(client, anchor, 'cash_flow_statement', 'CF-2', 'period_amount')
    assert bank_trace['amount'] == '50.00'
    assert {source['source_type'] for item in bank_trace['components']
            for source in item['sources']} == {EntityType.BANK_ENTRY.value}

    net_trace = _trace(client, anchor, 'cash_flow_statement', 'CF-7', 'period_amount')
    assert net_trace['amount'] == '150.00'
    assert _trace_total(net_trace) == 150


def _seed_knowledge_catalog(db):
    from knowledge.catalog import load_default_catalog
    from knowledge.seed import apply_catalog
    apply_catalog(db, load_default_catalog())
    db.commit()


def test_report_trace_case_judgement_applicable_and_unknown_for_sample_line(client, db):
    _seed_knowledge_catalog(db)
    expense = client.post('/api/expenses', json={
        "functional_category": '管理费用',
        'category': '房租', 'amount': '200.00', 'expense_date': '2026-09-10',
        'payment_method': 'private_advance', 'payment_status': 'unpaid',
        'advancer_name': '虚构垫付人', 'advance_date': '2026-09-10',
    }, headers=headers())
    assert expense.status_code == 200, expense.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'quarterly', 'date': '2026-09-30'},
                        headers=headers()).json()

    trace = _trace(client, _report_anchor(report), 'balance_sheet', 'BS-39', 'end_amount')
    by_id = {rule['id']: rule for rule in trace['rules']}
    judgement = by_id['ACC-BS-039']['case_judgement']
    assert judgement['rule_id'] == 'ACC-BS-039'
    assert judgement['status'] == 'applicable', judgement
    assert judgement['basis']
    assert judgement['facts']
    assert by_id['ACC-GL-2241']['case_judgement']['status'] == 'unknown'


def test_report_trace_case_judgement_manual_when_inventory_classification_missing(client, db):
    _seed_knowledge_catalog(db)
    opening = client.post('/api/opening-balances', json={
        "cash_balance": 0, "bank_balance": 0, "accounts_receivable": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        'date': '2026-01-01', 'inventory_value': '113.00', 'paid_in_capital': '113.00',
    }, headers=headers())
    assert opening.status_code == 200, opening.text
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'quarterly', 'date': '2026-09-30'},
                        headers=headers()).json()

    trace = _trace(client, _report_anchor(report), 'balance_sheet', 'BS-9', 'end_amount')
    judgement = next(rule['case_judgement'] for rule in trace['rules']
                     if rule['id'] == 'ACC-BS-009')
    assert judgement['status'] == 'manual', judgement
    assert judgement['facts'] == []


def _seed_production_cost_move(db, move_date, amount='2087.00'):
    """直写一笔 4001 借方已过账凭证，布置在产品成本挂账场景（仅布置数据）。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == 'test').one()
    post_manual_move(db, ledger.id,
                     [(PRODUCTION_COST, Decimal(amount), Decimal('0'))], move_date)


def test_report_trace_case_judgement_v2_inventory_uses_production_cost_caliber(client, db):
    """ACC-BS-009 v2（2026-11-02 生效）下钻：4001 在产品按新口径并入判断，不再 unknown。"""
    _seed_knowledge_catalog(db)
    _seed_production_cost_move(db, datetime(2026, 11, 20))
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'monthly', 'date': '2026-11-30'},
                        headers=headers()).json()

    trace = _trace(client, _report_anchor(report), 'balance_sheet', 'BS-9', 'end_amount')
    judgement = next(rule['case_judgement'] for rule in trace['rules']
                     if rule['id'] == 'ACC-BS-009')
    assert judgement['status'] == 'applicable', judgement
    facts = {fact['label']: fact['value'] for fact in judgement['facts']}
    assert facts['在产品'] == '2087.00', judgement['facts']


def test_report_trace_case_judgement_v1_inventory_keeps_legacy_caliber(client, db):
    """ACC-BS-009 v1（历史期间）下钻仍按 1402 旧口径：4001 余额不冒充存货四类组成。"""
    _seed_knowledge_catalog(db)
    _seed_production_cost_move(db, datetime(2026, 9, 20))
    report = client.get('/api/financial-reports/cwbb-xqykjzz',
                        params={'report_type': 'monthly', 'date': '2026-09-30'},
                        headers=headers()).json()

    trace = _trace(client, _report_anchor(report), 'balance_sheet', 'BS-9', 'end_amount')
    judgement = next(rule['case_judgement'] for rule in trace['rules']
                     if rule['id'] == 'ACC-BS-009')
    assert judgement['status'] == 'manual', judgement
    assert '存货四类以外的科目' in judgement['basis'], judgement
