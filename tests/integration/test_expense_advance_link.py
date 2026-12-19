from helpers import field
from decimal import Decimal

H = {'X-Account-ID': '1', 'X-Operator': 'user'}
USER = {'X-Account-ID': '1', 'X-Operator': 'user'}

def _confirmed(client, response):
    if response.status_code == 202:
        return client.post('/api/confirm/' + field(response.json(), "confirm_token"), headers=USER)
    return response

def _create(client, **extra):
    return client.post('/api/expenses', headers=H, json={
        "functional_category": '管理费用', "payment_status": 'unpaid',
        'category': '房租', 'amount': '100.00', 'expense_date': '2026-09-10',
        'payment_method': 'private_advance', **extra,
    })

def test_direct_expense_requires_actual_advancer_and_payment_date(client):
    # 私户垫付必须写实际垫付人与垫付日期：三档都该 422 + VALIDATION_ERROR
    # （原来只断 >= 400，500 也算过，钉不出「业务拒绝」与「服务器炸了」的区别）
    for label, resp in (
        ("缺垫付人与日期", _create(client)),
        ("只缺日期", _create(client, advancer_name='虚构甲')),
        ("垫付日期与费用日期不同", _create(client, advancer_name='虚构甲',
                                            advance_date='2026-09-11')),
    ):
        assert resp.status_code == 422, f"{label}: {resp.text}"
        assert field(resp.json(), "error", "code") == 'VALIDATION_ERROR', label
    assert client.get('/api/expenses', headers=H).json()['total'] == 0

def test_direct_expense_has_one_voucher_one_advance_and_reversal_guard(client):
    opening=client.post('/api/opening-balances',headers=H,json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        'date':'2026-01-01','bank_balance':'100.00','paid_in_capital':'100.00'})
    assert opening.status_code == 200, opening.text
    # 垫付偿还是真金白银从银行出款（手工现金未开放），必须先有本账本银行账户及余额。
    bank = client.post('/api/bank-accounts', headers=H, json={
        'bank_name': '虚构偿还基本户', 'account_number': 'REPAY-0001', 'balance': 0})
    assert bank.status_code in (200, 201), bank.text
    bank_id = field(bank.json(), 'id')
    funded = client.post('/api/bank-transactions', headers=H, json={
        'bank_account_id': bank_id, 'transaction_type': 'inflow', 'amount': '500.00',
        'transaction_date': '2026-09-01', 'description': '虚构入金',
        'client_request_id_l1': 'repay-fund-0001'})
    assert funded.status_code in (200, 201), funded.text
    before=client.get('/api/finance/journal/moves',headers=H).json()['total']
    created = _create(client, advancer_name='虚构甲', advance_date='2026-09-10')
    assert created.status_code == 200, created.text
    expense_id=field(created.json(), "entity_id")
    advances=client.get('/api/personal-advances',headers=H).json()['items']
    assert len(advances)==1
    advance=advances[0]
    assert advance['advancer_name']=='虚构甲' and Decimal(str(advance['remaining_amount']))==100
    assert advance['settled_entity_type']=='expense_direct' and advance['settled_entity_id']==expense_id
    assert client.get('/api/finance/journal/moves',headers=H).json()['total']==before+1
    duplicate=client.post('/api/payments',headers=H,json={
        "withholding_tax_amount": 0,'payment_type':'expense',
        'related_entity_type':'expense','related_entity_id':expense_id,'amount':'25.00',
        'payment_method':'company','payment_date':'2026-10-01','description':'虚构偿还'})
    assert duplicate.status_code>=400, duplicate.text
    repay=client.post(f"/api/personal-advances/{advance['id']}/repay",headers=H,
                      json={'amount':'25','repayment_date':'2026-10-01',
                            'bank_account_id': bank_id})
    assert repay.status_code==200, repay.text
    rejected=_confirmed(client,client.post(f'/api/expenses/{expense_id}/reverse',headers=H))
    assert rejected.status_code>=400, rejected.text
    repayment_id=field(repay.json(), "data", "repayment")['id']
    undone=_confirmed(client,client.post(f"/api/personal-advances/{advance['id']}/repayments/{repayment_id}/reverse",headers=H))
    assert undone.status_code==200, undone.text
    reversed_expense=_confirmed(client,client.post(f'/api/expenses/{expense_id}/reverse',headers=H))
    assert reversed_expense.status_code==200, reversed_expense.text
    advance=client.get(f"/api/personal-advances/{advance['id']}",headers=H).json()
    assert advance['is_reversed'] is True
    assert Decimal(str(client.get('/api/personal-advances/totals',headers=H).json()['remaining_amount']))==0

def test_new_standalone_tax_advance_cannot_skip_tax_period_checks(client):
    r=client.post('/api/personal-advances',headers=H,json={'advancer_name':'虚构甲','amount':'100.00',
       'advance_date':'2026-10-15','debit_account_code':'222105','description':'虚构所得税'})
    assert r.status_code>=400, r.text
    assert client.get('/api/personal-advances/totals',headers=H).json()['remaining_amount']==0

def test_edit_cannot_turn_posted_company_expense_into_private_advance(client):
    created=client.post('/api/expenses',headers=H,json={
        "functional_category": '管理费用', "payment_status": 'unpaid','category':'房租','amount':'100',
        'expense_date':'2026-09-10','payment_method':'company'})
    expense_id=field(created.json(), "entity_id")
    changed=client.put(f'/api/expenses/{expense_id}',headers=H,json={'payment_method':'private_advance'})
    assert changed.status_code>=400, changed.text
    assert client.get('/api/personal-advances/totals',headers=H).json()['remaining_amount']==0
