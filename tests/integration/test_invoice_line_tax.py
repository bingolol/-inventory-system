"""发票行税额：多税率销售票、单行采购票、行/票不平拒绝。"""
import uuid
from decimal import Decimal

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers
from models import Invoice, PurchaseOrder, ReturnAllocation, SaleOrder, Inventory
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn
from tests.integration.test_purchase_invoice_vat import _amounts, _headers, _stock, _switch_to_general


from tests.integration.test_red_invoice_lines import _business_rows, _seed_stock
from tests.integration.test_order_http_batch_contract_0e import _draft


def _with_actual_partner(client, payload):
    # All these scenarios exercise actual line-level tax, not missing partner
    # or ambiguous procurement purpose. Register that specific counterparty
    # through the real HTTP entry before sending the original tax facts.
    payload = dict(payload)
    if payload['direction'] == 'out':
        partner, _ = api_create_customer(client, _headers(), name=payload['counterparty_name'])
    else:
        partner, _ = api_create_supplier(client, _headers(), name=payload['counterparty_name'])
        payload['purpose'] = 'resale'  # all purchase cases assert 1405 goods
    payload['partner_id'] = partner
    return payload


def _post_quick(client, payload, *, reject_without_writes=None):
    payload = _with_actual_partner(client, payload)
    if reject_without_writes is not None:
        before = _business_rows(reject_without_writes)
    response = client.post('/api/invoices/quick', json=payload, headers=_headers())
    if reject_without_writes is not None:
        assert _business_rows(reject_without_writes) == before, response.text
    return response


def _stocked_product(client, quantity=100):
    product, _ = api_create_product(client, _headers())
    _seed_stock(client, product, quantity=quantity)
    return product


def _sale_invoice_payload(product_a, product_b, *, line_tax_b='6.00', header_tax='19.00'):
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-SALE-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'out',
        'invoice_type': 'ordinary',
        'amount_with_tax': '219.00',
        'tax_amount': header_tax,
        'tax_rate': None,
        'counterparty_name': '虚构客户',
        'seller_name': '本账本',
        'buyer_name': '虚构客户',
        'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'sale_order_action': 'auto_create',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
            {'product_id': product_b, 'quantity': 2, 'unit_price': '50.00',
             'tax_rate': '0.06', 'tax_amount': line_tax_b, 'amount_with_tax': '106.00'},
        ],
    }


def test_multi_rate_sale_invoice_with_line_tax_persists_and_reconciles(client, db):
    _switch_to_general(client)
    product_a = _stocked_product(client)
    product_b, _ = api_create_product(client, _headers())
    _seed_stock(client, product_b)
    payload = _sale_invoice_payload(product_a, product_b)
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == payload['invoice_no']).one()
    assert invoice.tax_rate_l1 is None
    assert invoice.related_order_type == 'sale_order'
    items = sorted(invoice.items, key=lambda item: item.id)
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in items] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('6.00'), Decimal('106.00')),
    ]
    assert sum(item.total_price_l1 for item in items) == Decimal('200.00')
    assert sum(item.tax_amount_l1 for item in items) == Decimal('19.00')
    assert sum(item.amount_with_tax_l1 for item in items) == Decimal('219.00')
    order = db.get(SaleOrder, invoice.related_order_id)
    assert order.source_invoice_id == invoice.id
    assert order.account_id == get_account_id()
    assert order.total_price_l1 == Decimal('219.00') and order.tax_amount_l1 == Decimal('19.00')
    assert [(row.product_id, row.quantity_l1, row.total_price_l1) for row in sorted(order.items, key=lambda i: i.id)] == [
        (product_a, 1, Decimal('100.00')), (product_b, 2, Decimal('100.00')),
    ]
    voucher = db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, get_account_id()), source_type='sale_order',
        source_id=order.id, state='posted', is_reversal=False).one()
    amounts = _voucher_amounts(db, voucher.id)
    assert amounts['1122'] == (Decimal('219.00'), Decimal('0.00'))
    assert amounts['6001'] == (Decimal('0.00'), Decimal('200.00'))
    assert amounts['222101'] == (Decimal('0.00'), Decimal('19.00'))
    assert amounts['6401'] == (Decimal('150.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('150.00'))
    for product, remaining in ((product_a, 99), (product_b, 98)):
        inventory = db.query(Inventory).filter_by(account_id=get_account_id(), product_id=product).one()
        assert inventory.quantity_l4 == remaining
        assert inventory.total_value_l4 == Decimal('50.00') * remaining


def test_line_tax_sum_mismatch_is_rejected_atomically(client, db):
    _switch_to_general(client)
    product_a = _stocked_product(client)
    product_b = _stocked_product(client)
    payload = _sale_invoice_payload(product_a, product_b, line_tax_b='5.00')
    response = _post_quick(client, payload, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED", response.text
    assert '行税额' in response.text or '行合计' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == 0


@pytest.mark.parametrize("line_gross", [
    pytest.param('113.00', id="显式给行含税"),
    pytest.param(None, id="只给行税额-走归一路径"),
])
def test_single_line_purchase_line_tax_persists(client, db, line_gross):
    """单行进项票：行税额与行含税都要落到发票行和自动生成的采购行上。

    两轮只有「item 里给不给 amount_with_tax」不同：
    - 显式给：原样落库，不被重算；
    - 不给：走归一化路径由行税额推出含税。
    两条路径都必须得到 tax=13.00 / gross=113.00，所以断言取并集。
    """
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    invoice_no = f'LINE-SINGLE-{uuid.uuid4().hex[:10].upper()}'
    item = {
        'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
        'tax_rate': '0.13', 'tax_amount': '13.00',
    }
    if line_gross is not None:
        item['amount_with_tax'] = line_gross
    payload = {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no,
        'direction': 'in',
        'invoice_type': 'ordinary',
        'amount_with_tax': '113.00',
        'tax_amount': '13.00',
        'tax_rate': '0.13',
        'counterparty_name': '虚构供应商',
        'seller_name': '虚构供应商',
        'buyer_name': '本账本',
        'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [item],
    }
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    invoice_item = invoice.items[0]
    assert invoice_item.tax_amount_l1 == Decimal('13.00')
    assert invoice_item.amount_with_tax_l1 == Decimal('113.00')
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.items[0].tax_amount_l1 == Decimal('13.00')
    assert order.items[0].amount_with_tax_l1 == Decimal('113.00')
    assert order.source_invoice_id == invoice.id and order.account_id == get_account_id()
    quantities = _amounts(db, order.id)
    assert quantities['1405'] == (Decimal('113.00'), Decimal('0.00'))
    assert quantities['2202'] == (Decimal('0.00'), Decimal('113.00'))
    assert '222102' not in quantities
    stock_move, stock = _stock(db, order.id, product_id)
    assert stock_move.total_cost_l2 == Decimal('113.00')
    assert stock.quantity_l4 == 1 and stock.total_value_l4 == Decimal('113.00')


def test_line_tax_missing_does_not_rewrite_explicit_gross(client, db):
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-BAD-GROSS-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': '114.00', 'tax_amount': '13.00', 'tax_rate': '0.13',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'amount_with_tax': '114.00',
        }],
    }, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED", response.text
    assert '行含税' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == 0


def _multi_line_purchase_payload(product_a, product_b, *, invoice_type='special'):
    return {

        # GT-D06：专票只有认证才抵扣；本组用例验证专票行税额分摊，按已认证专票录入
        "certification_status": 'certified' if invoice_type == 'special' else 'n_a',
        "certification_date": '2026-06-15' if invoice_type == 'special' else None,
        "is_red_invoice": False,
        'invoice_no': f'LINE-BUY-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in',
        'invoice_type': invoice_type,
        'amount_with_tax': '219.00',
        'tax_amount': '19.00',
        'tax_rate': None,
        'counterparty_name': '虚构供应商',
        'seller_name': '虚构供应商',
        'buyer_name': '本账本',
        'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
            {'product_id': product_b, 'quantity': 2, 'unit_price': '50.00',
             'tax_rate': '0.06', 'tax_amount': '6.00', 'amount_with_tax': '106.00'},
        ],
    }


def _voucher_amounts(db, move_id):
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move_id).all()
    amounts = {}
    for code, debit, credit in rows:
        before_debit, before_credit = amounts.get(code, (Decimal("0.00"), Decimal("0.00")))
        assert debit is not None and credit is not None
        amounts[code] = (before_debit + debit, before_credit + credit)
    return amounts


def test_multi_line_special_purchase_with_line_tax_uses_line_costs(client, db):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    payload = _multi_line_purchase_payload(product_a, product_b)
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == payload['invoice_no']).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.total_price_l1 == Decimal('219.00')
    assert order.tax_amount_l1 == Decimal('19.00')
    items = sorted(order.items, key=lambda item: item.id)
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in items] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('6.00'), Decimal('106.00')),
    ]
    amounts = _amounts(db, order.id)
    assert amounts['1405'] == (Decimal('200.00'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('19.00'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('219.00'))
    move_a, inv_a = _stock(db, order.id, product_a)
    move_b, inv_b = _stock(db, order.id, product_b)
    assert move_a.total_cost_l2 == Decimal('100.00')
    assert move_b.total_cost_l2 == Decimal('100.00')
    assert inv_a.total_value_l4 == Decimal('100.00')
    assert inv_b.total_value_l4 == Decimal('100.00')


def test_multi_line_ordinary_purchase_with_line_tax_uses_gross_costs(client, db):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    payload = _multi_line_purchase_payload(product_a, product_b, invoice_type='ordinary')
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == payload['invoice_no']).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    amounts = _amounts(db, order.id)
    assert amounts['1405'] == (Decimal('219.00'), Decimal('0.00'))
    assert '222102' not in amounts
    assert amounts['2202'] == (Decimal('0.00'), Decimal('219.00'))
    move_a, inv_a = _stock(db, order.id, product_a)
    move_b, inv_b = _stock(db, order.id, product_b)
    assert move_a.total_cost_l2 == Decimal('113.00')
    assert move_b.total_cost_l2 == Decimal('106.00')
    assert inv_a.total_value_l4 == Decimal('113.00')
    assert inv_b.total_value_l4 == Decimal('106.00')


def test_multi_line_partial_return_uses_original_line_amounts(client, db):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    payload = _multi_line_purchase_payload(product_a, product_b)
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text
    order_id = response.json()['data']['related_order_id']

    request = {
        'return_date': '2026-06-20', 'reason': '虚构部分退货',
        'idempotency_key': uuid.uuid4().hex,
        'items': [{'product_id': product_a, 'quantity': 1},
                  {'product_id': product_b, 'quantity': 1}],
    }
    url = f'/api/purchases/{order_id}/return'
    returned = client.post(url, headers=_headers(), json=request)
    assert returned.status_code == 200, returned.text
    receipt = returned.json()['data']['return_receipt']
    assert returned.json()['data']['idempotent_replay'] is False
    assert receipt['order_id'] == order_id and Decimal(receipt['total_with_tax']) == Decimal('166.00')
    doc = db.get(PurchaseReturn, receipt['return_id'])
    assert doc.original_order_id == order_id
    assert doc.move_id == receipt['move_id'] and doc.ledger_id == get_existing_ledger_id(db, get_account_id())
    voucher = db.get(AccountMove, doc.move_id)
    assert voucher.source_type == 'purchase_return' and voucher.source_id == doc.id
    assert voucher.state == 'posted' and voucher.ledger_id == doc.ledger_id
    amounts = _voucher_amounts(db, voucher.id)
    assert amounts['2202'] == (Decimal('166.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('150.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('16.00'))
    _, inv_a = _stock(db, order_id, product_a)
    _, inv_b = _stock(db, order_id, product_b)
    assert inv_a.total_value_l4 == Decimal('0.00')
    assert inv_b.total_value_l4 == Decimal('50.00')
    allocations = db.query(ReturnAllocation).filter_by(
        account_id=get_account_id(), order_id=order_id, order_type='purchase_order',
        return_type='purchase_return', return_id=doc.id).all()
    assert {(row.product_id, row.quantity, row.current_cost, row.current_tax) for row in allocations} == {
        (product_a, Decimal(1), Decimal('100.00'), Decimal('13.00')),
        (product_b, Decimal(1), Decimal('50.00'), Decimal('3.00')),
    }
    before_replay = _business_rows(db)
    replay = client.post(url, headers=_headers(), json=request)
    assert replay.status_code == 200, replay.text
    assert replay.json()['data']['idempotent_replay'] is True
    assert replay.json()['data']['return_receipt'] == receipt
    assert _business_rows(db) == before_replay
    changed = client.post(url, headers=_headers(), json=dict(request, reason='不同退货事实'))
    assert changed.status_code == 409, changed.text
    assert changed.json()['error']['code'] == 'DUPLICATE_ENTRY', changed.text
    assert _business_rows(db) == before_replay


def test_three_line_mixed_rate_purchase_reconciles(client, db):
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(3)]
    payload = {

        "certification_status": 'certified', "certification_date": '2026-06-15',
        "is_red_invoice": False,
        'invoice_no': f'LINE-3-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in', 'invoice_type': 'special',
        'amount_with_tax': '327.00', 'tax_amount': '27.00', 'tax_rate': None,
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [
            {'product_id': products[0], 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
            {'product_id': products[1], 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.01', 'tax_amount': '1.00', 'amount_with_tax': '101.00'},
            {'product_id': products[2], 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
        ],
    }
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == payload['invoice_no']).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.total_price_l1 == Decimal('327.00')
    assert order.tax_amount_l1 == Decimal('27.00')
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in sorted(order.items, key=lambda item: item.id)] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('1.00'), Decimal('101.00')),
        (Decimal('13.00'), Decimal('113.00')),
    ]
    amounts = _amounts(db, order.id)
    assert amounts['1405'] == (Decimal('300.00'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('27.00'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('327.00'))


def test_multi_line_sale_missing_line_tax_is_rejected(client, db):
    _switch_to_general(client)
    product_a = _stocked_product(client)
    product_b = _stocked_product(client)
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-SALE-BAD-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': '226.00', 'tax_amount': '26.00', 'tax_rate': '0.13',
        'counterparty_name': '虚构客户', 'seller_name': '本账本', 'buyer_name': '虚构客户',
        'issue_date': '2026-06-15', 'sale_order_action': 'auto_create',
        "business_date": '2026-06-15',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
            {'product_id': product_b, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
        ],
    }, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    assert '逐行税额' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before


def test_purchase_item_update_cannot_drop_line_tax(client, db):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    payload = _multi_line_purchase_payload(product_a, product_b)
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text
    order_id = response.json()['data']['related_order_id']
    order = db.get(PurchaseOrder, order_id)
    assert order.status == 'completed' and order.source_invoice_id is not None
    original_amounts = _amounts(db, order.id)
    physical = _business_rows(db)
    before = {
        path: client.get(path, headers=_headers()).json()
        for path in ('/api/invoices', '/api/purchases', '/api/inventory', '/api/finance/journal/moves')
    }
    updated = client.put(f'/api/purchases/{order_id}', headers=_headers(), json={
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
            {'product_id': product_b, 'quantity': 2, 'unit_price': '50.00', 'tax_rate': '0.06'},
        ],
    })
    assert updated.status_code == 409, updated.text
    assert updated.json()['error']['code'] == 'ORDER_NOT_EDITABLE', updated.text
    assert _business_rows(db) == physical
    assert _amounts(db, order_id) == original_amounts
    assert before == {
        path: client.get(path, headers=_headers()).json()
        for path in ('/api/invoices', '/api/purchases', '/api/inventory', '/api/finance/journal/moves')
    }
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).one()
    assert all(item.tax_amount_l1 is not None for item in order.items)
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in sorted(order.items, key=lambda item: item.id)] == [
        (Decimal('13.00'), Decimal('113.00')), (Decimal('6.00'), Decimal('106.00')),
    ]
    assert order.tax_amount_l1 == Decimal('19.00') and order.total_price_l1 == Decimal('219.00')


def test_single_line_line_tax_mismatch_is_rejected(client, db):
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    payload = {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-BAD-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in',
        'invoice_type': 'ordinary',
        'amount_with_tax': '113.00',
        'tax_amount': '13.00',
        'tax_rate': '0.13',
        'counterparty_name': '虚构供应商',
        'seller_name': '虚构供应商',
        'buyer_name': '本账本',
        'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '12.00', 'amount_with_tax': '113.00',
        }],
    }
    response = _post_quick(client, payload, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED", response.text
    assert '行税额' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == 0


def test_multi_line_cent_difference_is_rejected(client, db):
    """规格边界：Σ行与整票差 0.01 也必须拒绝，不静默吸收尾差。"""
    _switch_to_general(client)
    product_a = _stocked_product(client)
    product_b = _stocked_product(client)
    payload = _sale_invoice_payload(product_a, product_b)
    payload['amount_with_tax'] = '219.01'
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, payload, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED", response.text
    assert '不平' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before


def test_duplicate_product_lines_are_rejected(client, db):
    """口径4：同一商品两行按票据异常拒绝，不静默合并。"""
    _switch_to_general(client)
    product_id = _stocked_product(client)
    payload = _sale_invoice_payload(product_id, product_id)
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, payload, reject_without_writes=db)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "ORDER_DUPLICATE_PRODUCT", response.text
    assert '重复' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before


def test_unposted_purchase_draft_cannot_write_invoice_line_tax(client, db):
    """无票历史草稿的真实可编辑入口，不能登记伪造票面行税额。"""
    draft_id, product, _ = _draft(db, client, 'purchases')
    url = f"/api/purchases/{draft_id}"
    valid = client.put(url, headers=_headers(), json={"items": [{
        "product_id": product, "quantity": 1, "unit_price": "100.00", "tax_rate": "0",
    }], "inventory_account_code": "1405"})
    assert valid.status_code == 200, valid.text
    db.expire_all()
    draft = db.get(PurchaseOrder, draft_id)
    assert draft.status == 'pending' and draft.source_invoice_id is None
    assert draft.total_price_l1 == Decimal('100.00') and draft.tax_amount_l1 == Decimal('0.00')
    assert db.query(AccountMove).filter_by(source_type='purchase_order', source_id=draft_id).count() == 0
    before = _business_rows(db)
    response = client.put(url, headers=_headers(), json={"items": [{
        "product_id": product, "quantity": 1, "unit_price": "100.00",
        "tax_rate": "0.13", "tax_amount": "13.00", "amount_with_tax": "113.00",
    }], "inventory_account_code": "1405"})
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'VALIDATION_ERROR'
    assert '行税额' in response.text
    assert _business_rows(db) == before


def test_line_tax_foreign_party_cannot_post_even_with_balanced_lines(client, db):
    _switch_to_general(client)
    product_a = _stocked_product(client)
    product_b = _stocked_product(client)
    payload = _with_actual_partner(client, _sale_invoice_payload(product_a, product_b))
    account = client.post('/api/accounts', headers=_headers(), json={
        'name': '合成行税外账', 'code': 'LINE-TAX-OTHER', 'type': 'company',
        'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
    })
    assert account.status_code == 200, account.text
    foreign, _ = api_create_customer(client, make_headers(account_id=account.json()['id']),
                                     name=payload['counterparty_name'])
    before = _business_rows(db)
    rejected = client.post('/api/invoices/quick', headers=_headers(), json=dict(payload, partner_id=foreign))
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'VALIDATION_ERROR', rejected.text
    assert '不属于当前账本' in rejected.text
    assert _business_rows(db) == before
    accepted = client.post('/api/invoices/quick', headers=_headers(), json=payload)
    assert accepted.status_code == 200, accepted.text
    invoice = db.query(Invoice).filter_by(account_id=get_account_id(), invoice_no=payload['invoice_no']).one()
    order = db.get(SaleOrder, invoice.related_order_id)
    assert order.customer_id == payload['partner_id'] and order.source_invoice_id == invoice.id
    assert order.total_price_l1 == Decimal('219.00') and order.tax_amount_l1 == Decimal('19.00')
