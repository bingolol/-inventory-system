"""报表预检必须定位具体业务来源，不以同商品汇总代替。"""
from datetime import date
from decimal import Decimal

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import make_headers, get_account_id
from models import Inventory, OperationLog, PurchaseOrder, StockMove
from models_finance import AccountMove
from services.accounting_periods import is_period_closed
from tests.fixtures.report_xls_template import build_template
from tests.integration.test_ledger_identity import _physical_snapshot


def _payload(quantity, day, reason, key):
    return {
        'quantity': quantity, 'adjust_date': day, 'reason': reason,
        'idempotency_key': key, 'approved': False, 'gain_account_code': '6601',
    }


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=(
        'operation_logs', 'audit_logs', 'auth_audit_logs', 'user_tokens',
        'pre_commit_check_logs', 'pending_confirms', 'pending_command_confirms',
    ))


def _adjust_logs(db, h, product):
    db.rollback()
    return [(row.id, row.business_source, row.detail) for row in db.query(OperationLog).filter_by(
        account_id=int(h['X-Account-ID']), entity_type='inventory', entity_id=product,
        operation='adjust').order_by(OperationLog.id)]


def _reject_adjustment(client, db, h, product, payload, expected, *, code='VALIDATION_ERROR', status=422):
    before = _snapshot(db)
    logs = _adjust_logs(db, h, product)
    response = client.put(f'/api/inventory/{product}', json=payload, headers=h)
    assert response.status_code == status, response.text
    error = response.json()['error']
    assert error['code'] == code and expected in error['data']['details'], error
    assert _snapshot(db) == before
    assert _adjust_logs(db, h, product) == logs
    return error


def _adjust(client, h, product, payload, *, delta, amount, expected_day=None):
    response = client.put(f'/api/inventory/{product}', json=payload, headers=h)
    assert response.status_code == 200, response.text
    inv = response.json()
    assert inv['quantity'] == payload['quantity'] and inv['idempotent_replay'] is False
    identity = inv['adjustment_id']
    assert type(identity) is int and identity > 0
    receipt = inv['adjustment_receipt']['original_receipt']
    assert receipt['adjustment_id'] == identity and receipt['product_id'] == product
    assert receipt['adjust_date'] == (expected_day or payload['adjust_date'])
    assert Decimal(receipt['delta']) == Decimal(delta) and Decimal(receipt['amount']) == Decimal(amount)
    assert type(receipt['transition_voucher_id']) is int and receipt['transition_voucher_id'] > 0
    assert receipt['original_facts_available'] is True
    # Exact original by stable key, not the latest adjustment of this product.
    read = client.get(f'/api/inventory/{product}/adjustment-by-key',
                      params={'idempotency_key': payload['idempotency_key']}, headers=h)
    assert read.status_code == 200, read.text
    assert read.json()['found'] is True and read.json()['original_receipt'] == receipt
    return receipt


def _verified_empty_stock(client, db, h, product, purchase_day, sale_day):
    # A real completed purchase proves the inventory classification from the
    # actual original GL. Sell that one item on the actual next day to retain
    # the original stocktake's zero opening quantity/value, not a fake 1405.
    supplier_name = '合成已核实盘点原采购供应商'
    customer_name = '合成已核实盘点原销售客户'
    supplier, _ = api_create_supplier(client, h, name=supplier_name)
    customer, _ = api_create_customer(client, h, name=customer_name)
    line = {'product_id': product, 'quantity': 1, 'unit_price': '1000.00', 'tax_rate': '0'}
    common = {'invoice_type': 'ordinary', 'certification_status': 'n_a',
              'amount_with_tax': '1000.00', 'tax_amount': '0.00', 'tax_rate': '0',
              'is_red_invoice': False, 'items': [line]}
    purchase = client.post('/api/invoices/quick', json={**common,
        'invoice_no': f'READINESS-PURCHASE-{product}', 'direction': 'in',
        'seller_name': supplier_name, 'buyer_name': '本公司', 'counterparty_name': supplier_name,
        'partner_id': supplier, 'issue_date': purchase_day, 'business_date': purchase_day,
        'purchase_order_action': 'auto_create', 'payment_method': 'company', 'purpose': 'resale',
    }, headers=h)
    assert purchase.status_code == 200, purchase.text
    purchase_id = purchase.json()['data']['related_order_id']
    sale = client.post('/api/invoices/quick', json={**common,
        'invoice_no': f'READINESS-SALE-{product}', 'direction': 'out',
        'seller_name': '本公司', 'buyer_name': customer_name, 'counterparty_name': customer_name,
        'partner_id': customer, 'issue_date': sale_day, 'business_date': sale_day,
        'sale_order_action': 'auto_create',
    }, headers=h)
    assert sale.status_code == 200, sale.text
    sale_id = sale.json()['data']['related_order_id']
    db.rollback()
    account = int(h['X-Account-ID'])
    original = db.query(PurchaseOrder).filter_by(account_id=account, id=purchase_id).one()
    assert original.inventory_account_code_l3 == '1405' and original.status == 'completed'
    moves = db.query(StockMove).filter_by(account_id=account, product_id=product).order_by(
        StockMove.move_date_l1, StockMove.id).all()
    assert [(row.source_type, row.source_id, row.quantity_l1, row.total_cost_l2)
            for row in moves] == [
                ('purchase_order', purchase_id, Decimal(1), Decimal(1000)),
                ('sale_order', sale_id, Decimal(-1), Decimal(1000)),
            ]
    inv = db.query(Inventory).filter_by(account_id=account, product_id=product).one()
    assert inv.quantity_l4 == 0 and inv.total_value_l4 == Decimal(0)


def _report(client, h, report_type, day):
    response = client.get('/api/financial-reports/cwbb-xqykjzz',
                          params={'report_type': report_type, 'date': day}, headers=h)
    assert response.status_code == 200, response.text
    return response.json()


def _suspect(report):
    return [row for row in report['precheck']['issues'] if row['code'] == 'suspicious_source']


def _assert_suspect_source(issues, receipt):
    issue, = issues
    assert issue['amount'] == '1000.00'
    source = issue['sources']['business_source']
    assert issue['sources']['product_id'] == receipt['product_id']
    assert source['id'] == receipt['adjustment_id'] and source['date'] == receipt['adjust_date']
    assert source['status'] == 'posted'


def test_future_test_adjustment_does_not_taint_historical_regular_adjustment(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构跨期调整产品')
    september = {**_payload(1, '2026-09-20', '正式盘盈', 'READINESS-Q3-GAIN'), 'unit_cost': '1000'}
    # The old fixture omitted the first-intent identity. The missing key must
    # still reject without creating any real inventory/GL/adjustment audit.
    missing_key = dict(september)
    del missing_key['idempotency_key']
    error = _reject_adjustment(client, db, h, product, missing_key, 'idempotency_key')
    assert error['data']['fields'] == ['idempotency_key']
    unclassified = _reject_adjustment(client, db, h, product, september,
        '未有唯一可核实存货分类', code='TRUTH_SOURCE_FIELD_MISSING')
    assert unclassified['data']['field'] == 'inventory_account_code'
    _verified_empty_stock(client, db, h, product, '2026-09-01', '2026-09-02')
    regular = _adjust(client, h, product, september, delta=1, amount='1000')
    october_payload = {**_payload(2, '2026-10-20', '调整测试', 'READINESS-OCT-GAIN'), 'unit_cost': '1000'}
    suspicious = _adjust(client, h, product, october_payload, delta=1, amount='1000')
    assert regular['adjustment_id'] != suspicious['adjustment_id']
    q3 = _report(client, h, 'quarterly', '2026-09-30')
    assert not _suspect(q3)
    october = _report(client, h, 'monthly', '2026-10-31')
    suspect = _suspect(october)
    assert len(suspect) == 1
    assert suspect[0]['amount'] == '1000.00'
    _assert_suspect_source(suspect, suspicious)


def test_unrelated_regular_adjustment_cannot_cancel_unreviewed_test_source(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构同商品不同来源')
    _verified_empty_stock(client, db, h, product, '2026-09-01', '2026-09-02')
    suspicious = _adjust(client, h, product,
                         {**_payload(1, '2026-09-20', '调整测试', 'READINESS-SUSPECT-GAIN'), 'unit_cost': '1000'},
                         delta=1, amount='1000')
    loss_payload = _payload(0, '2026-09-21', '正式盘亏', 'READINESS-UNRELATED-LOSS')
    _reject_adjustment(client, db, h, product, {**loss_payload, 'unit_cost': '1000'}, '盘亏单位成本只能取实际账面移动平均成本')
    loss = _adjust(client, h, product, loss_payload, delta=-1, amount='1000')
    assert loss['adjustment_id'] != suspicious['adjustment_id']
    report = _report(client, h, 'quarterly', '2026-09-30')
    assert any(row['code'] == 'suspicious_source' for row in report['precheck']['issues'])
    _assert_suspect_source(_suspect(report), suspicious)


def test_non_padded_business_date_is_normalized_before_historical_cutoff(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构非补零日期来源')
    _verified_empty_stock(client, db, h, product, '2026-01-01', '2026-01-02')
    raw = {**_payload(1, '2026-1-10', '调整测试', 'READINESS-JAN-GAIN'), 'unit_cost': '1000'}
    _reject_adjustment(client, db, h, product, {**raw, 'adjust_date': '2026-2-30'},
                       '盘点实际日期必须为 YYYY-MM-DD')
    actual = _adjust(client, h, product, raw, delta=1, amount='1000',
                     expected_day='2026-01-10')
    db.rollback()
    move = db.get(AccountMove, actual['transition_voucher_id'])
    stock = db.get(StockMove, actual['stock_move_id'])
    assert move.date_l1 == stock.move_date_l1.date() == date(2026, 1, 10)
    logs = _adjust_logs(db, h, product)
    assert len(logs) == 1 and logs[0][1]['date'] == '2026-01-10'
    report = _report(client, h, 'quarterly', '2026-09-30')
    assert any(row['code'] == 'suspicious_source' for row in report['precheck']['issues'])
    _assert_suspect_source(_suspect(report), actual)


    before = _snapshot(db)
    replay = client.put(f'/api/inventory/{product}', json=raw, headers=h)
    assert replay.status_code == 200, replay.text
    assert replay.json()['idempotent_replay'] is True
    assert replay.json()['adjustment_receipt']['original_receipt'] == actual
    assert _snapshot(db) == before and _adjust_logs(db, h, product) == logs
    _reject_adjustment(client, db, h, product, {**raw, 'adjust_date': '2026-1-11'},
                       '相同盘点原次键', code='DUPLICATE_ENTRY', status=409)

    # The independently approved gain uses the same correct actual date.
    approved = client.post(f'/api/inventory/{product}/approve', json={
        'adj_id': actual['adjustment_id'], 'disposition': 'gain',
        'approve_date': '2026-1-10', 'gain_account_code': '6601',
    }, headers=h)
    assert approved.status_code == 200, approved.text
    db.rollback()
    approval_move = db.get(AccountMove, approved.json()['move_id'])
    assert approval_move.date_l1 == date(2026, 1, 10)
    assert approval_move.source_id == actual['adjustment_id']


def test_non_padded_approved_stocktake_respects_closed_period_and_replay(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构同事务盘点规范日期')
    _verified_empty_stock(client, db, h, product, '2026-01-01', '2026-01-02')
    raw = {**_payload(1, '2026-1-10', '正式盘盈', 'READINESS-APPROVED-DATE'),
           'unit_cost': '1000', 'approved': True, 'disposition': 'gain'}
    receipt = _adjust(client, h, product, raw, delta=1, amount='1000', expected_day='2026-01-10')
    assert receipt['approval_date'] == '2026-01-10'
    assert type(receipt['approval_voucher_id']) is int
    db.rollback()
    transition = db.get(AccountMove, receipt['transition_voucher_id'])
    approval = db.get(AccountMove, receipt['approval_voucher_id'])
    assert transition.id != approval.id and transition.date_l1 == approval.date_l1 == date(2026, 1, 10)
    assert transition.source_id == approval.source_id == receipt['adjustment_id']

    closed = client.post('/api/finance/month-close',
                         json={'period': '2026-01', 'require_confirm': False}, headers=h)
    assert closed.status_code == 200, closed.text
    db.rollback()
    assert is_period_closed(db, int(h['X-Account-ID']), date(2026, 1, 10))

    before = _snapshot(db)
    logs = _adjust_logs(db, h, product)
    same = client.put(f'/api/inventory/{product}', json=raw, headers=h)
    assert same.status_code == 200, same.text
    assert same.json()['idempotent_replay'] is True
    assert same.json()['adjustment_receipt']['original_receipt'] == receipt
    assert _snapshot(db) == before and _adjust_logs(db, h, product) == logs
    blocked = client.put(f'/api/inventory/{product}', json={
        **raw, 'quantity': 2, 'adjust_date': '2026-1-11', 'idempotency_key': 'READINESS-CLOSED-DATE',
    }, headers=h)
    assert blocked.status_code == 409, blocked.text
    err = blocked.json()['error']
    assert err['code'] == 'PERIOD_CLOSED' and err['data']['period'] == '2026-01'
    assert _snapshot(db) == before and _adjust_logs(db, h, product) == logs


def test_new_test_reason_without_inventory_movement_does_not_look_like_legacy_unknown(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    unchanged, _ = api_create_product(client, h, name='虚构无变化库存商品')
    # New no-op counts are rejected; do not fabricate ledger or a test-source
    # adjustment log just to receive a successful HTTP response.
    _reject_adjustment(client, db, h, unchanged,
                       _payload(0, '2026-09-21', '调整测试，仅演示无库存流水', 'READINESS-UNCHANGED'),
                       '实际盘点与当前库存相同，无库存或凭证调整')
    assert _adjust_logs(db, h, unchanged) == []
    report = _report(client, h, 'quarterly', '2026-09-30')
    assert not _suspect(report)


def _blocked_preview(preview, receipt):
    assert preview['ready'] is False
    _assert_suspect_source(_suspect(preview['report']), receipt)
    assert any(row['kind'] == 'report_precheck' and row['code'] == 'suspicious_source'
               and row['level'] == 'must_fix' for row in preview['gate']['blockers'])


def _blocked_export(response, receipt):
    assert response.status_code == 422, response.text
    error = response.json()['error']
    assert error['code'] == 'REPORT_NOT_READY'
    _assert_suspect_source([row for row in error['data']['issues'] if row['code'] == 'suspicious_source'], receipt)
    assert any(row['kind'] == 'report_precheck' and row['code'] == 'suspicious_source'
               for row in error['data']['blockers'])


def test_suspicious_source_blocks_report_finalization_and_template_export(client, db):
    h = make_headers(operator='user', account_id=get_account_id())
    product, _ = api_create_product(client, h, name='虚构报表阻断异常来源')
    _verified_empty_stock(client, db, h, product, '2026-09-01', '2026-09-02')
    receipt = _adjust(client, h, product,
                      {**_payload(1, '2026-09-15', '调整测试', 'READINESS-EXPORT-GAIN'), 'unit_cost': '1000'},
                      delta=1, amount='1000')
    template = build_template()
    form = {'report_type': 'quarterly', 'date': '2026-09-30'}
    files = {'template': ('虚构模板.xls', template)}
    before = _snapshot(db)
    preview = client.post('/api/export/cwbb-xqykjzz/preview', data=form, files=files, headers=h)
    assert preview.status_code == 200, preview.text
    assert preview.json()['ready'] is False
    _blocked_preview(preview.json(), receipt)
    exported = client.post('/api/export/cwbb-xqykjzz', data={**form,
        'expected_fingerprint': preview.json()['fingerprint']}, files=files, headers=h)
    assert exported.status_code == 422, exported.text
    assert exported.json()['error']['code'] == 'REPORT_NOT_READY'
    _blocked_export(exported, receipt)
    assert _snapshot(db) == before

    # Saving an immutable review snapshot is not declaring it ready.
    # The actual same-version export must not bypass the verified source gate.
    report = _report(client, h, 'quarterly', '2026-09-30')
    saved = client.post('/api/report-versions', json={**form,
        'basis_note': '保留疑似测试来源待人工核对，不作为报送定稿',
        'expected_fingerprint': report['prepared_fingerprint']}, headers=h)
    assert saved.status_code == 200, saved.text
    version = saved.json()
    _assert_suspect_source(_suspect(version['snapshot']), receipt)
    current = _snapshot(db)
    fixed = client.post(f"/api/report-versions/{version['id']}/export/preview", files=files, headers=h)
    assert fixed.status_code == 200, fixed.text
    _blocked_preview(fixed.json(), receipt)
    denied = client.post(f"/api/report-versions/{version['id']}/export", files=files,
        data={'expected_fingerprint': fixed.json()['fingerprint']}, headers=h)
    _blocked_export(denied, receipt)
    assert _snapshot(db) == current
