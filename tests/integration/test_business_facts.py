"""#31 业务事实来源、领用/报销状态与新增待办的公开接口验收（独立工作区）。"""
from tests.helpers import headers
from factories import api_create_product, api_create_supplier, add_confirmed_identity_baseline

AS_OF = '2026-10-24'




def personal_purchase(client, request_headers, name='虚构设备垫付.pdf'):
    """在指定账本登记一笔事实完整的个人垫付采购，不执行入账。"""
    intake = client.post('/api/intakes/upload', files={
        'file': (name, b'%PDF-fictional-fact-' + name.encode(), 'application/pdf')}, headers=request_headers)
    assert intake.status_code == 200, intake.text
    intake_id = intake.json()['id']
    supplier_id, _ = api_create_supplier(client, request_headers, name='虚构设备供应商')
    product_id, _ = api_create_product(client, request_headers, name='虚构设备')
    draft = client.patch(f'/api/intakes/{intake_id}', json={
        'invoice_no': name, 'direction': 'in', 'invoice_type': 'special',
        'counterparty_name': '虚构设备供应商', 'issue_date': '2026-10-02',
        'tax_rate': '0.13', 'amount_with_tax': '113.00', 'tax_amount': '13.00'}, headers=request_headers)
    assert draft.status_code == 200, draft.text
    saved = client.patch(f'/api/intakes/{intake_id}/business/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id, 'amount_with_tax': '113.00',
        'tax_amount': '13.00', 'input_tax_deducted': False,
        'items': [{'product_id': product_id, 'quantity': 2, 'unit_price': '56.50', 'tax_rate': '0.13'}],
        'settlement': 'personal', 'settlement_date': '2026-09-29', 'settlement_amount': '113.00',
        'advancer_name': '虚构垫付人'}}, headers=request_headers)
    assert saved.status_code == 200, saved.text
    return intake_id


def todos(client, as_of=AS_OF, h=None, **params):
    response = client.get('/api/business-todos', params={'as_of': as_of, **params}, headers=h or headers())
    assert response.status_code == 200, response.text
    return response.json()


def facts(client, as_of=AS_OF, h=None):
    response = client.get('/api/business-facts', params={'as_of': as_of}, headers=h or headers())
    assert response.status_code == 200, response.text
    return response.json()


def advance_fact(listing, advance_id, kind='reimbursement'):
    groups = listing['confirmed'] + listing['unconfirmed'] + listing['conflicts']
    return next(item for item in groups
                if item['subject_type'] == 'personal_advance' and item['subject_id'] == advance_id
                and item['fact_kind'] == kind)


def test_personal_advance_is_a_specific_todo_and_reimbursement_is_derived(client, db):
    account = client.post('/api/accounts', json={
        "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
        'name': '虚构事实账本', 'code': 'fictional-facts-advance'}, headers=headers())
    assert account.status_code == 200, account.text
    add_confirmed_identity_baseline(db, account.json()['id'], "small_scale")
    db.commit()
    h = headers(account.json()['id'])
    bank = client.post('/api/bank-accounts', json={
        "balance": 0,
        'bank_name': '虚构事实银行', 'account_number': 'FICTIONAL-FACT-BANK'}, headers=h)
    assert bank.status_code == 200, bank.text
    opening = client.post('/api/opening-balances', json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        'date': '2026-01-01', 'bank_balance': '200', 'paid_in_capital': '200'}, headers=h)
    assert opening.status_code == 200, opening.text
    intake_id = personal_purchase(client, h)
    task = next(row for row in todos(client, h=h)['items'] if row['key'] == f'intake:{intake_id}')
    assert task['kind'] == 'unposted_advance'
    assert task['title'].endswith('个人垫付未入账')
    assert task['source']['advancer_name'] == '虚构垫付人'
    assert task['source']['amount'] == '113.00'
    assert task['reason'].startswith('虚构垫付人 于 2026-09-29 垫付 113.00 元')

    base = f'/api/intakes/{intake_id}/business'
    preview = client.post(base + '/preview', headers=h).json()
    done = client.post(base + '/execute', json={'preview_token': preview['preview_token']}, headers=h).json()
    assert done['status'] == 'executed', done
    assert not any(row['key'] == f'intake:{intake_id}' for row in todos(client, h=h)['items'])
    advance_id = done['result']['personal_advance_id']

    item = advance_fact(facts(client, h=h), advance_id)
    assert item['value'] == '未报销'
    assert item['source'] == 'derived'
    assert item['source_type'] == 'derived'
    assert '已偿还 0' in item['source_detail']
    assert item['confirmed'] is True

    repay = client.post(f'/api/personal-advances/{advance_id}/repay', json={
        'amount': '113.00', 'repayment_date': '2026-10-20', 'description': '虚构全额报销',
        'bank_account_id': bank.json()['id']}, headers=h)
    assert repay.status_code == 200, repay.text
    item = advance_fact(facts(client, h=h), advance_id)
    assert item['value'] == '已报销'
    assert item['source'] == 'derived'
    assert '已偿还 113.00' in item['source_detail']


def _classified_opening(client, db, product_id, unit_cost):
    """One actual posted opening unit proves the inventory classification.

    A new product/explicit cost alone is not proof of its inventory account.
    Keep the subsequent real stocktake in these tests.
    """
    from decimal import Decimal
    from helpers import get_account_id
    from models import StockMove
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from services.general_ledger_identity import get_existing_ledger_id

    amount = Decimal(str(unit_cost))
    response = client.post('/api/opening-balances', json={
        "date": "2026-01-01", "cash_balance": "0", "bank_balance": "0",
        "bank_items": [], "accounts_receivable": "0", "inventory_value": str(amount),
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": str(amount), "retained_earnings": "0", "force": False,
        "items": [{"product_id": product_id, "quantity": 1, "unit_cost": str(amount)}],
    }, headers=headers())
    assert response.status_code == 200, response.text
    opening_id = response.json()['data']['id']
    assert response.json()['entity_id'] == opening_id
    db.rollback()
    account_id = get_account_id()
    ledger_id = get_existing_ledger_id(db, account_id)
    stock = db.query(StockMove).filter_by(account_id=account_id, product_id=product_id,
                                         source_type='product_opening').one()
    assert stock.source_id == opening_id and stock.quantity_l1 == 1
    assert stock.total_cost_l2 == amount
    voucher = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type='opening_balance',
                                               source_id=opening_id, state='posted').one()
    lines = {account.code: (line.debit_l2, line.credit_l2)
             for line, account in db.query(AccountMoveLine, LedgerAccount).join(
                 LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
                 AccountMoveLine.move_id == voucher.id).all()}
    assert lines == {'1405': (amount, Decimal('0')), '3001': (Decimal('0'), amount)}
    db.rollback()


def test_usage_status_is_derived_without_manual_record(client, db):
    """没有人工记录的商品也要按库存流水显示领用状态，不能只显示已记录项。"""
    product_id, _ = api_create_product(client, headers(), name='虚构无记录材料')
    payload = {
        'quantity': 3, 'adjust_date': '2026-09-20', 'reason': '期初盘点',
        'idempotency_key': 'fact-usage-derived-opening', 'unit_cost': 10}
    journal_before = client.get('/api/finance/journal/moves', headers=headers()).json()
    rejected = client.put(f'/api/inventory/{product_id}', json=payload, headers=headers())
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'TRUTH_SOURCE_FIELD_MISSING'
    assert rejected.json()['error']['data']['field'] == 'inventory_account_code'
    assert client.get('/api/finance/journal/moves', headers=headers()).json() == journal_before
    from models import StockMove
    from helpers import get_account_id
    db.rollback()
    assert db.query(StockMove).filter_by(account_id=get_account_id(), product_id=product_id).count() == 0
    db.rollback()
    _classified_opening(client, db, product_id, 10)
    adjust = client.put(f'/api/inventory/{product_id}', json=payload, headers=headers())
    assert adjust.status_code == 200, adjust.text
    assert adjust.json()['quantity'] == 3

    listing = facts(client)
    item = next(row for row in listing['confirmed']
                if row['subject_type'] == 'product' and row['subject_id'] == product_id
                and row['fact_kind'] == 'usage')
    assert item['value'] == '在库'
    assert item['source'] == 'derived'
    assert '净数量 3 件' in item['source_detail']


def test_usage_status_prefers_stock_flow_and_shows_conflict_without_merging(client, db):
    product_id, _ = api_create_product(client, headers(), name='虚构备用维修材料')
    _classified_opening(client, db, product_id, 10)
    adjust = client.put(f'/api/inventory/{product_id}', json={
        'quantity': 2, 'adjust_date': '2026-09-20', 'reason': '期初盘点',
        'idempotency_key': 'fact-usage-conflict-opening', 'unit_cost': 10}, headers=headers())
    assert adjust.status_code == 200, adjust.text
    assert adjust.json()['quantity'] == 2

    recorded = client.post('/api/business-facts', json={
        'as_of': AS_OF, 'subject_type': 'product', 'subject_id': product_id, 'fact_kind': 'usage',
        'value': '备用', 'source_type': 'user_statement',
        'source_detail': '用户 2026-10-26 口述：材料仍在公司，留作以后维修', 'confirmed': True}, headers=headers())
    assert recorded.status_code == 200, recorded.text
    item = recorded.json()['fact']
    assert item['value'] == '备用'
    assert item['source'] == 'recorded'
    assert item['source_label'] == '用户口述'
    assert item['updated_at']
    assert '净数量 2 件' in item['basis']
    assert item['conflict'] is False

    conflicting = client.post('/api/business-facts', json={
        'as_of': AS_OF, 'subject_type': 'product', 'subject_id': product_id, 'fact_kind': 'usage',
        'value': '已领用', 'source_type': 'screenshot',
        'source_detail': '虚构截图显示材料已出库', 'confirmed': True}, headers=headers())
    assert conflicting.status_code == 200, conflicting.text
    conflict = conflicting.json()['fact']
    assert conflict['value'] == '待核对'
    assert conflict['source'] == 'conflict'
    assert conflict['recorded']['value'] == '已领用'
    assert conflict['derived']['value'] == '在库'
    listing = facts(client)
    assert any(row['subject_id'] == product_id and row['value'] == '待核对' for row in listing['conflicts'])
    # 不自动合并：人工记录仍是用户最后录入的值，账面无变化。
    assert not any(row['subject_id'] == product_id for row in listing['confirmed'])


def test_unconfirmed_fact_is_separated_and_source_is_required(client):
    product_id, _ = api_create_product(client, headers(), name='虚构未确认材料')
    missing_source = client.post('/api/business-facts', json={
        'as_of': AS_OF, 'subject_type': 'product', 'subject_id': product_id, 'fact_kind': 'usage',
        'value': '在库', 'source_type': 'user_statement', 'source_detail': '   ', 'confirmed': False}, headers=headers())
    assert missing_source.status_code == 422, missing_source.text
    assert missing_source.json()['error']['code'] == 'FACT_INPUT_INVALID'

    pending = client.post('/api/business-facts', json={
        'as_of': AS_OF, 'subject_type': 'product', 'subject_id': product_id, 'fact_kind': 'usage',
        'value': '在库', 'source_type': 'system_query', 'source_detail': '账本查询 2026-10-26，尚未与用户核对',
        'confirmed': False}, headers=headers())
    assert pending.status_code == 200, pending.text
    listing = facts(client)
    assert any(row['subject_id'] == product_id for row in listing['unconfirmed'])
    assert not any(row['subject_id'] == product_id for row in listing['confirmed'])


def test_suspected_test_inventory_todo_defers_without_touching_books(client, db):
    product_id, _ = api_create_product(client, headers(), name='虚构测试库存商品')
    _classified_opening(client, db, product_id, 1000)
    adjust = client.put(f'/api/inventory/{product_id}', json={
        'quantity': 2, 'adjust_date': '2026-09-15', 'reason': '调整测试，仅隔离验收',
        'idempotency_key': 'fact-inventory-todo-opening', 'unit_cost': 1000},
        headers=headers())
    assert adjust.status_code == 200, adjust.text
    original = adjust.json()['adjustment_receipt']['original_receipt']
    assert original['product_id'] == product_id
    assert original['direction'] == 'gain'
    from decimal import Decimal
    assert Decimal(original['delta']) == 1 and Decimal(original['amount']) == 1000
    assert original['transition_voucher_id'] > 0 and adjust.json()['quantity'] == 2
    task = next(row for row in todos(client)['items'] if row['kind'] == 'suspicious_inventory')
    assert task['source']['amount'] == '1000.00'
    assert task['source']['product_id'] == product_id
    assert task['source']['business_source']['id'] == original['adjustment_id']
    assert '不自动删除' in task['reason']

    before = client.get('/api/finance/journal/moves', headers=headers()).json()
    saved = client.post('/api/business-todos/decision', json={
        'key': task['key'], 'as_of': AS_OF, 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'defer', 'reason': '用户暂缓，等待盘点原始记录'}, headers=headers())
    assert saved.status_code == 200, saved.text
    after = next(row for row in todos(client)['items'] if row['key'] == task['key'])
    assert after['status'] == 'deferred'
    assert client.get('/api/finance/journal/moves', headers=headers()).json() == before


def test_declared_but_unpaid_todo_is_driven_by_declaration_status(client):
    declaration = client.post('/api/tax/income-tax-declaration', json={
        "special_business_prepaid": 0,
        'period': '2026-Q3', 'declared_prepaid_cumulative': '0', 'actual_tax_payable': '30',
        'tax_supplement': '30', 'source_evidence': '虚构 A200000 申报截图'}, headers=headers())
    assert declaration.status_code == 200, declaration.text
    task = next(row for row in todos(client)['items'] if row['kind'] == 'declared_unpaid')
    assert task['key'].startswith('declaration:income_tax:')
    assert task['tax_kind'] == 'income_tax'
    assert task['period_start'] == '2026-07-01'
    assert task['period_end'] == '2026-09-30'
    assert task['source']['declared_amount'] == '30.00'
    assert task['source']['paid_amount'] == '0.00'
    assert task['source']['remaining_amount'] == '30.00'
    assert task['reason'].startswith('申报快照应缴 30.00 元')

    saved = client.post('/api/business-todos/decision', json={
        'key': task['key'], 'as_of': AS_OF, 'expected_fingerprint': task['fingerprint'],
        'expected_revision': 0, 'action': 'defer', 'reason': '用户暂缓缴款，先核对申报原件'}, headers=headers())
    assert saved.status_code == 200, saved.text
    after = next(row for row in todos(client)['items'] if row['key'] == task['key'])
    assert after['status'] == 'deferred'
    assert todos(client)['active_count'] == sum(
        row['status'] != 'deferred' for row in todos(client)['items'])


def test_fact_query_failure_is_explicit_not_an_empty_answer(client):
    from main import app
    from database import get_db

    previous = app.dependency_overrides[get_db]

    class UnavailableDatabase:
        def query(self, *args):
            raise ConnectionError('虚构数据库不可用')

    app.dependency_overrides[get_db] = lambda: UnavailableDatabase()
    try:
        response = client.get('/api/business-facts', params={'as_of': AS_OF}, headers=headers())
        assert response.status_code == 503, response.text
        error = response.json()['error']
        assert error['code'] == 'FACT_QUERY_FAILED'
        assert error['action'] == 'retry'
    finally:
        app.dependency_overrides[get_db] = previous
