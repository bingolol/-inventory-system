"""红字发票行级税额、原票行关联、部分红冲、折让与跨期（#90）。"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, get_stock, make_headers
from models import Invoice, InvoiceItem, OperationLog, ReturnAllocation, StockMove
from models_finance import (
    AccountMove, AccountMoveLine, AccountPeriod, Ledger, LedgerAccount,
)
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_purchase_invoice_linked_advance_result import _snapshot


def _business_rows(db):
    # Complete physical business row comparison; auth and genuine refused
    # attempt audit records are not financial effects.
    return tuple((name, rows) for name, rows in _snapshot(db)
                 if name not in {"operation_logs", "auth_audit_logs", "user_tokens"})


def _post_quick(client, payload):
    # This suite concerns red-line and quantity semantics, not unspecified
    # counterparties or procurement purpose. Establish those real prerequisites
    # for its blue auto-create fixtures through the ordinary HTTP entry.
    payload = dict(payload)
    if payload.get('is_red_invoice') is False:
        direction = payload['direction']
        action = 'sale_order_action' if direction == 'out' else 'purchase_order_action'
        if payload.get(action) == 'auto_create':
            creator = api_create_customer if direction == 'out' else api_create_supplier
            if 'partner_id' not in payload:
                payload['partner_id'], _ = creator(client, _headers(), name=payload['counterparty_name'])
            if direction == 'in':
                payload.setdefault('purpose', 'resale')  # tests assert 1405 goods
    return client.post('/api/invoices/quick', json=payload, headers=_headers())


def _seed_stock(client, product_id, quantity=100, unit_cost='50.00'):
    # An unclassified adjustment is not an opening source. Use the real
    # completed resale purchase so both stock and its 1405 voucher exist.
    supplier_id, _ = api_create_supplier(client, _headers())
    response = client.post('/api/purchases/no-invoice', headers=_headers(), json={
        'supplier_id': supplier_id, 'business_date': '2026-01-01',
        'payment_method': 'company', 'payment_status': 'unpaid', 'purpose': 'resale',
        'idempotency_key': uuid.uuid4().hex, 'evidence': '合成期初前真实采购',
        'items': [{'product_id': product_id, 'quantity': quantity, 'unit_price': unit_cost}],
    })
    assert response.status_code == 200, response.text
    inventory = client.get('/api/inventory', headers=_headers(), params={'page': 1, 'page_size': 500})
    assert inventory.status_code == 200, inventory.text
    stock, = [row for row in inventory.json()['items'] if row['product_id'] == product_id]
    assert stock['quantity'] == quantity
    assert Decimal(str(stock['total_value'])) == Decimal(unit_cost) * quantity


def _purchase_invoice(client, db, *, quantities=(2, 1), unit_price='100.00',
                      tax_rate='0.13', invoice_date='2026-06-15',
                      invoice_type='special'):
    products = [api_create_product(client, _headers())[0] for _ in quantities]
    items = []
    total_net = Decimal('0')
    total_tax = Decimal('0')
    for pid, qty in zip(products, quantities):
        net = (Decimal(unit_price) * qty).quantize(Decimal('0.01'))
        tax = (net * Decimal(tax_rate)).quantize(Decimal('0.01'))
        items.append({
            'product_id': pid, 'quantity': qty, 'unit_price': unit_price,
            'tax_rate': tax_rate, 'tax_amount': str(tax),
            'amount_with_tax': str(net + tax),
        })
        total_net += net
        total_tax += tax
    invoice_no = f'RED-ORIG-{uuid.uuid4().hex[:10].upper()}'
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'in', 'invoice_type': invoice_type,
        'amount_with_tax': str(total_net + total_tax),
        'tax_rate': None, 'tax_amount': str(total_tax),
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': invoice_date,
        "business_date": invoice_date,
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': items,
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    return invoice, products


def _sale_invoice(client, db, *, quantity=3, unit_price='100.00',
                  tax_rate='0.13', invoice_date='2026-06-15'):
    product, _ = api_create_product(client, _headers())
    _seed_stock(client, product, quantity=100, unit_cost='50.00')
    net = (Decimal(unit_price) * quantity).quantize(Decimal('0.01'))
    tax = (net * Decimal(tax_rate)).quantize(Decimal('0.01'))
    invoice_no = f'RED-SALE-{uuid.uuid4().hex[:10].upper()}'
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': str(net + tax), 'tax_rate': tax_rate,
        'tax_amount': str(tax), 'counterparty_name': '虚构客户',
        'seller_name': '本账本', 'buyer_name': '虚构客户',
        'issue_date': invoice_date, 'sale_order_action': 'auto_create',
        "business_date": invoice_date,
        'items': [{'product_id': product, 'quantity': quantity,
                   'unit_price': unit_price, 'tax_rate': tax_rate,
                   'tax_amount': str(tax), 'amount_with_tax': str(net + tax)}],
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    return invoice, product


def _red_items(original, rows):
    """rows: [(original_item_index, quantity, net, tax, gross)]"""
    original_items = sorted(original.items, key=lambda item: item.id)
    result = []
    for index, quantity, net, tax, gross in rows:
        item = original_items[index]
        result.append({
            'product_id': item.product_id,
            'quantity': quantity,
            'unit_price': str(item.unit_price_l1),
            'tax_rate': str(item.tax_rate_l1),
            'amount_without_tax': str(net),
            'tax_amount': str(tax),
            'amount_with_tax': str(gross),
            'original_invoice_item_id': item.id,
        })
    return result


def _post_red(client, original, items, *, change_type='return',
              change_date='2026-06-20', tax_rate=None, review_status=None, review_reason=None):
    net = sum(Decimal(str(it.get('amount_without_tax', '0'))) for it in items)
    tax = sum(Decimal(str(it.get('tax_amount', '0'))) for it in items)
    gross = sum(Decimal(str(it.get('amount_with_tax', '0'))) for it in items)
    payload = {

        "certification_status": 'n_a',
        'invoice_no': f'RED-{uuid.uuid4().hex[:10].upper()}',
        'direction': original.direction, 'invoice_type': original.invoice_type,
        'amount_with_tax': str(gross), 'amount_without_tax': str(net),
        'tax_rate': tax_rate, 'tax_amount': str(tax),
        'counterparty_name': original.counterparty_name,
        'seller_name': original.seller_name or '',
        'buyer_name': original.buyer_name or '',
        'issue_date': str(change_date),
        'is_red_invoice': True,
        'related_original_invoice_id': original.id,
        'change_type': change_type,
        'change_date': str(change_date),
        'items': items,
    }
    if review_status is not None:
        payload['review_status'] = review_status
    if review_reason is not None:
        payload['review_reason'] = review_reason
    return _post_quick(client, payload)


def _reverse(client, original_id, red_id):
    return client.post(
        f'/api/invoices/{original_id}/reverse',
        json={'red_invoice_id': red_id, 'reason': '虚构红冲测试'},
        headers=_headers(),
    )


def test_multi_line_red_missing_line_tax_is_rejected(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00'),
                                  (1, 1, '-100.00', '0.00', '-100.00')])
    items[1].pop('tax_amount')
    before = db.query(Invoice).count()

    response = _post_red(client, original, items)

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    db.expire_all()
    assert db.query(Invoice).count() == before


def test_red_line_requires_specific_original_line(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    items[0].pop('original_invoice_item_id')

    response = _post_red(client, original, items)

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'RED_INVOICE_LINE_LINK_REQUIRED'


def test_partial_red_return_only_reverses_mapped_line_and_once(client, db):
    _switch_to_general(client)
    original, products = _purchase_invoice(client, db)
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']

    first = _reverse(client, original.id, red_id)
    assert first.status_code == 200, first.text
    db.expire_all()
    red = db.get(Invoice, red_id)
    assert red.booked_date_l1 == date(2026, 6, 20)
    assert red.review_status_l1 == 'confirmed'
    assert db.get(Invoice, original.id).is_reversed is False

    moves = db.query(StockMove).filter(
        StockMove.source_id == red_id,
        StockMove.source_type == 'purchase_order_reversal',
    ).all()
    assert [(row.product_id, row.quantity_l1) for row in moves] == [
        (products[0], Decimal('-1'))]
    reverse_count = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice').count()

    def actual_receipt_logs():
        db.expire_all()
        return [(row.id, row.business_source) for row in db.query(OperationLog)
                .filter_by(account_id=get_account_id(), entity_type="invoice", entity_id=original.id)
                .order_by(OperationLog.id)
                if (row.business_source or {}).get("red_invoice_id") == red_id]

    before = _business_rows(db)
    receipt_logs = actual_receipt_logs()
    assert len(receipt_logs) == 1 and receipt_logs[0][1]["fingerprint"]
    second = _reverse(client, original.id, red_id)
    # 同一实际原红票、同一首次事实取原回执；真正改变首次冲红事实则拒。
    assert second.status_code == 200, second.text
    for key in ("original_invoice_id", "red_invoice_id", "red_amount_with_tax"):
        assert second.json()["data"][key] == first.json()["data"][key]
    assert "不重复冲红" in " ".join(second.json()["data"]["cascade"])
    assert _business_rows(db) == before
    changed = client.post(f'/api/invoices/{original.id}/reverse', headers=_headers(),
                          json={'red_invoice_id': red_id, 'reason': '不同冲红原因'})
    assert changed.status_code == 409, changed.text
    assert changed.json()["error"]["code"] == "DUPLICATE_ENTRY", changed.text
    assert _business_rows(db) == before
    assert actual_receipt_logs() == receipt_logs
    db.expire_all()
    assert db.query(StockMove).filter(
        StockMove.source_id == red_id,
        StockMove.source_type == 'purchase_order_reversal',
    ).count() == len(moves)
    assert db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice').count() == reverse_count


def test_two_partial_red_invoices_mark_original_only_after_full_coverage(client, db):
    _switch_to_general(client)
    original, products = _purchase_invoice(client, db)
    first_items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    first = _post_red(client, original, first_items)
    assert first.status_code == 200, first.text
    first_id = first.json()['data']['id']
    assert _reverse(client, original.id, first_id).status_code == 200
    db.expire_all()
    assert db.get(Invoice, original.id).is_reversed is False

    second_items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00'),
                                         (1, 1, '-100.00', '-13.00', '-113.00')])
    second = _post_red(client, original, second_items)
    assert second.status_code == 200, second.text
    second_id = second.json()['data']['id']
    response = _reverse(client, original.id, second_id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, original.id).is_reversed is True

    moves = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice',
        AccountMove.source_id.in_([first_id, second_id]),
    ).all()
    assert len(moves) == 2
    stock_moves = db.query(StockMove).filter(
        StockMove.source_id.in_([first_id, second_id]),
        StockMove.source_type == 'purchase_order_reversal',
    ).all()
    assert sum(abs(row.quantity_l1) for row in stock_moves) == Decimal('3')
    assert {row.product_id for row in stock_moves} == set(products)


def test_pending_red_can_be_confirmed_then_reversed(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    wrong_items = _red_items(original, [(0, 1, '-90.00', '-13.00', '-103.00')])
    created = _post_red(client, original, wrong_items)
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']
    red = db.get(Invoice, red_id)
    assert red.review_status_l1 == 'pending'
    assert red.booked_date_l1 is None
    assert (red.amount_without_tax_l1, red.tax_amount_l1, red.amount_with_tax_l1) == (
        Decimal('-90.00'), Decimal('-13.00'), Decimal('-103.00'))

    other = client.post('/api/accounts', headers=_headers(), json={
        'name': '合成红票范围第二账本', 'code': 'RED-UPDATE-OTHER', 'type': 'company',
        'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
    })
    assert other.status_code == 200, other.text
    foreign_headers = make_headers(account_id=other.json()['id'])
    correct_items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    correction = {'change_type': 'return', 'change_date': '2026-06-20',
                  'amount_without_tax': '-100.00', 'tax_amount': '-13.00',
                  'amount_with_tax': '-113.00', 'items': correct_items}

    before = _business_rows(db)
    foreign = client.put(f'/api/invoices/{red_id}', json=correction, headers=foreign_headers)
    assert foreign.status_code == 404, foreign.text
    assert foreign.json()['error']['code'] == 'INVOICE_NOT_FOUND', foreign.text
    assert _business_rows(db) == before
    mismapped = dict(correct_items[0], original_invoice_item_id=sorted(original.items, key=lambda row: row.id)[1].id)
    invalid = client.put(f'/api/invoices/{red_id}', json=dict(correction, items=[mismapped]), headers=_headers())
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()['error']['code'] == 'VALIDATION_ERROR', invalid.text
    assert _business_rows(db) == before

    updated = client.put(f'/api/invoices/{red_id}', json=correction, headers=_headers())
    assert updated.status_code == 200, updated.text
    db.expire_all()
    red = db.get(Invoice, red_id)
    assert red.review_status_l1 == 'confirmed'
    assert red.review_reason_l1 == ''
    assert red.booked_date_l1 is None
    assert (red.amount_without_tax_l1, red.tax_amount_l1, red.amount_with_tax_l1) == (
        Decimal('-100.00'), Decimal('-13.00'), Decimal('-113.00'))
    line, = red.items
    assert (line.product_id, line.original_invoice_item_id, line.quantity_l1) == (
        correct_items[0]['product_id'], correct_items[0]['original_invoice_item_id'], 1)
    assert (line.total_price_l1, line.tax_amount_l1, line.amount_with_tax_l1) == (
        Decimal('-100.00'), Decimal('-13.00'), Decimal('-113.00'))
    # Correction edits only the unbooked invoice evidence. No vouchers, stock,
    # receivables/payables or original blue invoice/lines may move yet.
    after = _business_rows(db)
    non_invoice = {name: rows for name, rows in before if name not in {"invoices", "invoice_items", "audit_logs"}}
    assert {name: rows for name, rows in after if name in non_invoice} == non_invoice
    original_rows = dict(before)['invoices']
    assert [row for row in dict(after)['invoices'] if row[0] == original.id] == [
        row for row in original_rows if row[0] == original.id]
    blue_rows = [row for row in dict(before)['invoice_items'] if row[1] == original.id]
    assert [row for row in dict(after)['invoice_items'] if row[1] == original.id] == blue_rows

    response = _reverse(client, original.id, red_id)
    assert response.status_code == 200, response.text
    db.expire_all()
    red = db.get(Invoice, red_id)
    assert red.booked_date_l1 == date(2026, 6, 20)
    voucher = db.query(AccountMove).filter_by(source_type='invoice', source_id=red_id,
                                             move_type='purchase_return').one()
    assert voucher.amount_total_l2 == Decimal('113.00')
    booked = _business_rows(db)
    rejected = client.put(f'/api/invoices/{red_id}', json=correction, headers=_headers())
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'VALIDATION_ERROR', rejected.text
    assert _business_rows(db) == booked


def test_pending_red_correction_unresolved_physical_write_rolls_back(client, db, monkeypatch):
    """真实HTTP进入本应可更正的待核票，模拟物理观察器报告未知写入仍须拒绝且整笔回滚。"""
    from domain.pre_commit_scope import IMPACT_FRAME_KEY, IMPACT_RECORDS_KEY
    import uow

    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    created = _post_red(client, original, _red_items(original, [(0, 1, '-90.00', '-13.00', '-103.00')]))
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']
    correct_items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    before = _business_rows(db)
    observe = uow.observe_after_flush
    injected = []

    def with_unknown_write(session):
        observe(session)
        frame = session.info.get(IMPACT_FRAME_KEY)
        if frame is None or type(frame.cmd).__name__ != "UpdateInvoice" or injected:
            return
        records = session.info.get(IMPACT_RECORDS_KEY, [])
        if any(row.get("frame") is frame and row.get("table") == "invoice_items"
               and row.get("operation") == "delete" for row in records):
            records.append({"frame": frame, "transaction": session.get_transaction(),
                            "table": "invoice_items", "operation": "unresolved_dml",
                            "reason": "synthetic_unknown_physical_row"})
            injected.append(True)

    monkeypatch.setattr(uow, "observe_after_flush", with_unknown_write)
    rejected = client.put(f'/api/invoices/{red_id}', headers=_headers(), json={
        'change_type': 'return', 'change_date': '2026-06-20', 'amount_without_tax': '-100.00',
        'tax_amount': '-13.00', 'amount_with_tax': '-113.00', 'items': correct_items,
    })
    assert injected == [True]
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()['error']
    assert error['code'] == 'RULE_VIOLATION', rejected.text
    assert error['data']['stage'] == 'pre_commit', rejected.text
    assert any(rule['rule_id'] == 'UNOBSERVED_WRITE' and rule['field'] == 'invoice_items'
               for rule in error['data']['violations']), rejected.text
    assert _business_rows(db) == before
    red = db.get(Invoice, red_id)
    assert red.review_status_l1 == 'pending'
    assert red.amount_with_tax_l1 == Decimal('-103.00')
    assert red.booked_date_l1 is None


def test_cross_period_return_allowed_when_original_period_closed(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db, invoice_date='2025-12-15')
    ledger = db.query(Ledger).first()
    db.add(AccountPeriod(
        ledger_id=ledger.id, name='2025-12',
        date_start=date(2025, 12, 1), date_end=date(2025, 12, 31),
        state='closed',
    ))
    db.commit()
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(
        client, original, items, change_type='return',
        change_date='2026-01-10')
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'confirmed'

    response = _reverse(client, original.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 1, 10)


def test_zero_tax_multi_line_red_saves_explicit_zero_and_reverses(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(
        client, db, tax_rate='0', invoice_type='ordinary')
    items = _red_items(original, [(0, 2, '-200.00', '0.00', '-200.00'),
                                  (1, 1, '-100.00', '0.00', '-100.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert [item.tax_amount_l1 for item in red.items] == [
        Decimal('0.00'), Decimal('0.00')]

    response = _reverse(client, original.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, original.id).is_reversed is True


def test_certified_input_invoice_red_is_pending(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    original.certification_status_l3 = 'certified'
    db.commit()
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'pending'
    assert '认证' in red.review_reason_l1

    response = _reverse(client, original.id, red.id)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'RED_INVOICE_REVIEW_REQUIRED'


def test_invoice_list_shows_partial_red_and_ignores_pending(client, db):
    """列表显示部分红冲；待核红票不计入已冲。

    原名字里的 draft 与实体状态不符：造出的红票是 review_status='pending'，
    系统里没有第四种 draft 状态。按实际改名。
    """
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']

    listed = client.get('/api/invoices?page_size=100', headers=_headers()).json()['items']
    original_row = next(row for row in listed if row['id'] == original.id)
    assert original_row['red_status'] == 'none'
    assert original_row['red_pending_count'] == 1
    assert Decimal(str(original_row['red_applied_with_tax'])) == Decimal('0.00')

    assert _reverse(client, original.id, red_id).status_code == 200
    listed = client.get('/api/invoices?page_size=100', headers=_headers()).json()['items']
    original_row = next(row for row in listed if row['id'] == original.id)
    red_row = next(row for row in listed if row['id'] == red_id)
    assert original_row['red_status'] == 'partial'
    assert Decimal(str(original_row['red_applied_with_tax'])) == Decimal('113.00')
    assert Decimal(str(original_row['remaining_with_tax'])) == Decimal('226.00')
    assert red_row['red_status'] == 'effective'
    assert red_row['original_invoice_no'] == original.invoice_no


def test_pending_red_not_counted_in_tax_aggregate(client, db):
    """待核（review_status='pending'）的红票不计入税额汇总。

    系统里没有独立的 draft 状态，红票建出来就是 pending；
    这条钉的是「待核红票不参与已冲口径」，不是草稿态。
    """
    _switch_to_general(client)
    original, _ = _sale_invoice(client, db, quantity=3, invoice_date='2026-06-15')
    items = _red_items(original, [(0, 1, '-100.23', '-12.77', '-113.00')])
    created = _post_red(
        client, original, items, change_date='2026-06-20',
        review_status='pending', review_reason='合成原票税额来源仍需人工复核')
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']
    red = db.get(Invoice, red_id)
    assert red.review_status_l1 == 'pending'
    assert red.booked_date_l1 is None

    from crud.finance.tax_declarations import aggregate_vat_invoices
    agg = aggregate_vat_invoices(
        db, get_account_id(), datetime(2026, 6, 1), datetime(2026, 7, 1))
    assert agg['output_tax_l1'] == Decimal('39.00')


def test_purchase_allowance_with_net_is_pending_and_blocked(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    original_item = sorted(original.items, key=lambda item: item.id)[0]
    items = [{
        'product_id': original_item.product_id, 'quantity': 0,
        'unit_price': str(original_item.unit_price_l1),
        'tax_rate': str(original_item.tax_rate_l1),
        'amount_without_tax': '-10.00', 'tax_amount': '-1.30',
        'amount_with_tax': '-11.30',
        'original_invoice_item_id': original_item.id,
    }]
    created = _post_red(client, original, items, change_type='allowance')
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'pending'
    assert '采购折让' in red.review_reason_l1

    response = _reverse(client, original.id, red.id)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'RED_INVOICE_REVIEW_REQUIRED'


def test_sale_return_uses_actual_red_invoice_tax(client, db):
    _switch_to_general(client)
    original, product = _sale_invoice(client, db, quantity=3)
    original_item = original.items[0]
    red_items = [{
        'product_id': product, 'quantity': 1,
        'unit_price': str(original_item.unit_price_l1),
        'tax_rate': str(original_item.tax_rate_l1),
        'amount_without_tax': '-100.23', 'tax_amount': '-12.77',
        'amount_with_tax': '-113.00',
        'original_invoice_item_id': original_item.id,
    }]
    created = _post_red(client, original, red_items, change_type='return')
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']
    order_id = original.related_order_id

    response = client.post(
        f'/api/sales/{order_id}/return', headers=_headers(),
        json={'return_date': '2026-06-20', 'reason': '实际红票退货',
              'idempotency_key': uuid.uuid4().hex,
              'red_invoice_id': red_id,
              'items': [{'product_id': product, 'quantity': 1}]})
    assert response.status_code == 200, response.text
    info = response.json()['data']['return_tax_info']
    assert info['tax_source'] == 'red_invoice'
    assert Decimal(info['actual_tax']) == Decimal('12.77')
    assert Decimal(info['tax_difference']) == Decimal('-0.23')
    db.expire_all()
    move = db.query(AccountMove).filter(
        AccountMove.source_type == 'sale_return').order_by(AccountMove.id.desc()).first()
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id).all()
    amounts = {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }
    assert amounts['6001'] == (Decimal('100.23'), Decimal('0.00'))
    assert amounts['222101'] == (Decimal('12.77'), Decimal('0.00'))
    assert amounts['1122'] == (Decimal('0.00'), Decimal('113.00'))
    assert db.get(Invoice, red_id).booked_date_l1 == date(2026, 6, 20)


def test_sale_return_without_red_marks_red_invoice_pending(client, db):
    _switch_to_general(client)
    original, product = _sale_invoice(client, db, quantity=3)
    order_id = original.related_order_id

    response = client.post(
        f'/api/sales/{order_id}/return', headers=_headers(),
        json={'return_date': '2026-06-20', 'reason': '红票未取得',
              'idempotency_key': uuid.uuid4().hex,
              'items': [{'product_id': product, 'quantity': 1}]})
    assert response.status_code == 200, response.text
    info = response.json()['data']['return_tax_info']
    assert info['red_invoice_pending'] is True
    assert info['tax_source'] == 'estimated'
    db.expire_all()
    allocation = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'sale_order',
        ReturnAllocation.order_id == order_id,
    ).order_by(ReturnAllocation.id.desc()).first()
    assert allocation.basis_json['red_invoice_pending'] is True


def test_same_product_multiple_blue_lines_now_rejected_at_db(client, db):
    """历史遗留的同票同商品蓝票行已无法再造（部分唯一索引兜底）。

    旧用例用 ORM 直插两条同商品蓝票行，验证红票逐行显式映射。蓝票同票同商品
    唯一下沉到 DB 后，这种蓝票状态本身已不可出现；红票多行分别冲不同原票行
    的放行由 test_invoice_blue_product_unique.py 在 DB 层按原票行 ID 验证。
    """
    _switch_to_general(client)
    product, _ = api_create_product(client, _headers())
    invoice_no = f'LEGACY-DUP-{uuid.uuid4().hex[:10].upper()}'
    original = Invoice(
        account_id=1, invoice_no=invoice_no, direction='out',
        invoice_type='ordinary', amount_without_tax_l1=Decimal('200.00'),
        tax_amount_l1=Decimal('26.00'), amount_with_tax_l1=Decimal('226.00'),
        counterparty_name='虚构客户', issue_date_l1=datetime(2026, 6, 15),
        is_red_invoice=False,
    certification_status_l3='n_a',
    change_type_l1='normal',
    review_status_l1='not_required',
    )
    db.add(original)
    db.flush()
    db.add(InvoiceItem(
        invoice_id=original.id, product_id=product, quantity_l1=1,
        unit_price_l1=Decimal('100.00'), tax_rate_l1=Decimal('0.13'),
        total_price_l1=Decimal('100.00'), tax_amount_l1=Decimal('13.00'),
        amount_with_tax_l1=Decimal('113.00'),
    ))
    db.flush()

    with pytest.raises(IntegrityError) as exc:
        db.add(InvoiceItem(
            invoice_id=original.id, product_id=product, quantity_l1=1,
            unit_price_l1=Decimal('100.00'), tax_rate_l1=Decimal('0.13'),
            total_price_l1=Decimal('100.00'), tax_amount_l1=Decimal('13.00'),
            amount_with_tax_l1=Decimal('113.00'),
        ))
        db.flush()
    assert 'UNIQUE constraint failed' in str(exc.value)
    assert 'invoice_items.invoice_id, invoice_items.product_id' in str(exc.value)
    db.rollback()


def test_sale_allowance_does_not_touch_inventory(client, db):
    _switch_to_general(client)
    original, product = _sale_invoice(client, db, quantity=3)
    original_item = original.items[0]
    items = [{
        'product_id': original_item.product_id, 'quantity': 0,
        'unit_price': str(original_item.unit_price_l1),
        'tax_rate': str(original_item.tax_rate_l1),
        'amount_without_tax': '-30.00', 'tax_amount': '-3.90',
        'amount_with_tax': '-33.90',
        'original_invoice_item_id': original_item.id,
    }]
    created = _post_red(client, original, items, change_type='allowance')
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']
    stock_before = db.query(StockMove).filter(
        StockMove.product_id == product).count()

    response = _reverse(client, original.id, red_id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.query(StockMove).filter(
        StockMove.product_id == product).count() == stock_before
    move = db.query(AccountMove).filter(
        AccountMove.source_type == 'invoice',
        AccountMove.source_id == red_id,
    ).one()
    assert move.amount_total_l2 == Decimal('33.90')
    assert db.get(Invoice, original.id).is_reversed is False


def test_red_amount_mismatch_is_stored_pending_and_blocks_reverse(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)
    items = _red_items(original, [(0, 1, '-90.00', '-13.00', '-103.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'pending'
    assert '差异待核' in red.review_reason_l1

    response = _reverse(client, original.id, red.id)
    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'RED_INVOICE_REVIEW_REQUIRED'


def test_closed_original_period_marks_correction_pending(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db, invoice_date='2025-12-15')
    ledger = db.query(Ledger).filter(Ledger.code == 'general-test').first()
    if ledger is None:
        ledger = db.query(Ledger).first()
    db.add(AccountPeriod(
        ledger_id=ledger.id, name='2025-12',
        date_start=date(2025, 12, 1), date_end=date(2025, 12, 31),
        state='closed',
    ))
    db.commit()
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(client, original, items, change_type='correction')
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'pending'
    assert '已月结' in red.review_reason_l1


def test_cross_period_return_posts_at_change_date(client, db):
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db, invoice_date='2025-12-15')
    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00')])
    created = _post_red(
        client, original, items, change_type='return',
        change_date='2026-01-10')
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']

    response = _reverse(client, original.id, red_id)
    assert response.status_code == 200, response.text
    db.expire_all()
    red = db.get(Invoice, red_id)
    assert red.booked_date_l1 == date(2026, 1, 10)
    move = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice',
        AccountMove.source_id == red_id,
    ).one()
    assert move.date_l1 == date(2026, 1, 10)
    stock = db.query(StockMove).filter(
        StockMove.source_id == red_id,
        StockMove.source_type == 'purchase_order_reversal',
    ).one()
    assert stock.move_date_l1.date() == date(2026, 1, 10)


def test_red_line_tail_diff_one_cent_accepted_two_cents_rejected(client, db):
    """红冲累计金额尾差边界（#145）：超原行一分内放行，二分即拒。

    expected 判定取自替换前 `Decimal("0.01")` 字面量的行为，
    换命名常量不得让原本可开的红票翻成超范围，也不得放行真实超冲。
    """
    _switch_to_general(client)
    original, _ = _purchase_invoice(client, db)

    tail = _red_items(original, [(0, 2, '-200.00', '-26.01', '-226.01')])
    created = _post_red(client, original, tail, change_type='return')
    assert created.status_code == 200, created.text
    red = db.get(Invoice, created.json()['data']['id'])
    assert red.review_status_l1 == 'confirmed'

    over = _red_items(original, [(1, 1, '-100.00', '-13.02', '-113.02')])
    rejected = _post_red(client, original, over, change_type='return')
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()['error']['code'] == 'RED_INVOICE_EXCEEDS_ORIGINAL'


# ── 发票行数量边界（#201 补强，自半年业务模拟移植并升级为错误码级断言）────
# 原用例断言 status_code in (200, 201, 400, 422)，四种结果全放行，等于没测。
# 规则本体（已核实生产正确，本组用例只钉行为，不改生产）：
#   - schemas/invoice.py:78 quantity ge=0 —— 0 在 schema 层有意放行，
#     因为销售折让红字行需要 qty=0（见上方 allowance 用例）；
#   - 真正的拦截在 commands/orders/_invoice.py:136-140：非红字票行数量 <= 0
#     抛 VALIDATION_ERROR「普通发票行数量必须大于 0」；
#   - 超库存出库在 engine_inventory.py:221 抛 VALIDATION_ERROR「库存不足」。


def _blue_sale_payload(product, *, quantity, unit_price='20.00', tag='QTY'):
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'BOUNDARY-{tag}-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': str(Decimal(unit_price) * max(quantity, 0)),
        'tax_rate': '0', 'tax_amount': '0.00',
        'counterparty_name': '虚构客户', 'seller_name': '本账本',
        'buyer_name': '虚构客户', 'issue_date': '2026-06-30',
        "business_date": '2026-06-30',
        'sale_order_action': 'auto_create',
        'items': [{'product_id': product, 'quantity': quantity,
                   'unit_price': unit_price, 'tax_rate': '0'}],
    }


def test_blue_invoice_zero_quantity_rejected_with_error_code(client):
    """蓝票行数量 0：必须 422 + VALIDATION_ERROR + 指定消息，而不是"随便什么状态码都算过"。"""
    product, _ = api_create_product(client, _headers())
    # GET /api/invoices 返回扁平 {total, items, summary}（schemas/common.py
    # PaginatedResponse）。用前后差值而不是 == 0，避免依赖"别人没留数据"。
    invoices_before = client.get('/api/invoices', headers=_headers()).json()['total']

    response = _post_quick(client, _blue_sale_payload(product, quantity=0))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body['error']['code'] == 'VALIDATION_ERROR'
    assert '普通发票行数量必须大于 0' in str(body['error'])
    # 拒绝必须无痕：一张票都没落
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == invoices_before


def test_blue_invoice_quantity_exceeding_stock_rejected_with_error_code(client):
    """超库存出库：422 + VALIDATION_ERROR + 「库存不足」，且库存数字不被扣减。"""
    product, _ = api_create_product(client, _headers())
    _seed_stock(client, product, quantity=10, unit_cost='50.00')

    response = _post_quick(
        client, _blue_sale_payload(product, quantity=99999, tag='BIG'))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body['error']['code'] == 'VALIDATION_ERROR'
    assert '库存不足' in str(body['error'])
    assert '需要出库99999' in str(body['error'])
    # 拒绝后库存仍是种子的 10，没被扣成负数
    assert get_stock(client, product) == 10


def test_blue_invoice_negative_quantity_rejected_at_schema(client):
    """负数量发票行：schema 层 422 +「不能小于 0」，且不留痕（#201 Step 4 移植）。

    与上面 qty=0 那条是**不同代码路径**：0 是 schema 有意放行（销售折让红字行
    需要 qty=0，见 allowance 用例）由命令层 _invoice.py:136 拦；负数则在
    schemas/invoice.py:78 的 `quantity: int = Field(..., ge=0)` 就弹回，
    命令层根本不会执行。原来在半年业务模拟里只断 `in (400, 422)`，
    422 与 400 都不区分来源，也不管是否落了半张票。
    """
    product = api_create_product(client, _headers())[0]
    invoices_before = client.get('/api/invoices', headers=_headers()).json()['total']

    response = _post_quick(client, _blue_sale_payload(product, quantity=-5, tag='NEG'))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body['error']['code'] == 'VALIDATION_ERROR'
    assert '不能小于 0' in str(body['error'])
    assert body['error']['data']['field'] == 'quantity'
    # 拒绝必须无痕：一张票都没多
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == invoices_before


def test_sale_without_stock_record_rejected(client):
    """对没有库存记录的商品出库：422 +「无库存记录」（#201 Step 4 移植）。

    这条原先注释写「库存不足」，实测消息是「无库存记录」——两个不同的分支：
    「有记录但不够」走 engine_inventory 的扣减校验（上面 99999 那条已钉），
    「压根没有记录」是查不到 StockRow 的另一条路径，别处没有覆盖。
    用新建商品（从未入库）保证落在后一条；get_stock 对两种情况都返回 0，
    所以只能靠消息文本区分，这正是本用例的价值。
    """
    product = api_create_product(client, _headers())[0]

    response = _post_quick(
        client, _blue_sale_payload(product, quantity=99999, tag='NOSTOCK'))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body['error']['code'] == 'VALIDATION_ERROR'
    assert '无库存记录' in str(body['error'])
    assert '库存不足' not in str(body['error'])


def _purchase_invoice_two_lines(client, db):
    """两行不同商品、不同单价与数量，逐行税额可区分（26 与 39）。"""
    products = [api_create_product(client, _headers())[0] for _ in range(2)]
    items = [
        {'product_id': products[0], 'quantity': 2, 'unit_price': '100.00',
         'tax_rate': '0.13', 'tax_amount': '26.00', 'amount_with_tax': '226.00'},
        {'product_id': products[1], 'quantity': 1, 'unit_price': '300.00',
         'tax_rate': '0.13', 'tax_amount': '39.00', 'amount_with_tax': '339.00'},
    ]
    invoice_no = f'RED-2LINE-{uuid.uuid4().hex[:10].upper()}'
    response = _post_quick(client, {
        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'in', 'invoice_type': 'special',
        'amount_with_tax': '565.00', 'tax_rate': '0.13', 'tax_amount': '65.00',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': items,
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    blue_items = sorted(invoice.items, key=lambda item: item.id)
    return invoice, products, blue_items


def test_two_line_red_reverses_tax_and_stock_per_mapped_blue_line(client, db):
    """两行红票分别冲两条不同蓝票行：金额与库存按行各自计算，不重复不遗漏。

    蓝票同票同商品已由部分唯一索引禁止，因此可映射的原票行只能各自对应
    不同商品；这里用两行不同商品、含税 113/339 来验证逐行链路——若把整票
    含税复制到每一行会得到 565 与 678，若只取首行会得到 113/113，两种错误
    都能被下面的凭证 2202 借方 452、1405 贷方 452 合计与两条 -1 库存冲减
    同时抓住。

    原票是未认证专票（GT-D06）：进项税不可抵扣，采购入账时税额已并入存货
    成本，因此冲红不得出现 222102，冲回的库存成本就是含税金额 452。
    """
    _switch_to_general(client)
    original, products, blue_items = _purchase_invoice_two_lines(client, db)
    assert [item.tax_amount_l1 for item in blue_items] == [
        Decimal('26.00'), Decimal('39.00')]

    items = _red_items(original, [(0, 1, '-100.00', '-13.00', '-113.00'),
                                  (1, 1, '-300.00', '-39.00', '-339.00')])
    created = _post_red(client, original, items)
    assert created.status_code == 200, created.text
    red_id = created.json()['data']['id']

    db.expire_all()
    red = db.get(Invoice, red_id)
    red_items = sorted(red.items, key=lambda item: item.id)
    assert red.tax_amount_l1 == Decimal('-52.00')
    assert [(item.product_id, item.tax_amount_l1) for item in red_items] == [
        (products[0], Decimal('-13.00')), (products[1], Decimal('-39.00'))]
    assert [item.original_invoice_item_id for item in red_items] == [
        item.id for item in blue_items]

    response = _reverse(client, original.id, red_id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, red_id).booked_date_l1 == date(2026, 6, 20)

    stock_moves = db.query(StockMove).filter(
        StockMove.source_id == red_id,
        StockMove.source_type == 'purchase_order_reversal',
    ).all()
    assert len(stock_moves) == 2
    assert sorted((row.product_id, row.quantity_l1) for row in stock_moves) == sorted([
        (products[0], Decimal('-1')), (products[1], Decimal('-1'))])

    move = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice',
        AccountMove.source_id == red_id,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id).all()
    amounts = {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }
    assert '222102' not in amounts
    assert amounts['1405'] == (Decimal('0.00'), Decimal('452.00'))
    assert amounts['2202'] == (Decimal('452.00'), Decimal('0.00'))
    assert db.get(Invoice, original.id).is_reversed is False
