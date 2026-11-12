"""发票行税额：多税率销售票、单行采购票、行/票不平拒绝。"""
import uuid
from decimal import Decimal

from commands.base import dispatch
from commands.product_commands import AdjustInventory
from database import SessionLocal, set_maintenance_mode
from factories import api_create_product
from helpers import get_account_id
from models import Invoice, PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from factories import ensure_test_product
from tests.integration.test_purchase_invoice_vat import _amounts, _headers, _stock, _switch_to_general


def _post_quick(client, payload):
    return client.post('/api/invoices/quick', json=payload, headers=_headers())


def _seed_stock(product_id, quantity=100, unit_cost='50.00'):
    set_maintenance_mode(True)
    session = SessionLocal()
    try:
        dispatch(AdjustInventory(
            account_id=get_account_id(),
            product_id=product_id,
            quantity=quantity,
            adjust_date='2026-01-01',
            reason='测试初始化库存',
            unit_cost=float(unit_cost),
            gain_account_code='6601', operator="test"), session)
        session.commit()
    finally:
        session.close()
        set_maintenance_mode(False)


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
    product_a = ensure_test_product()
    product_b, _ = api_create_product(client, _headers())
    _seed_stock(product_b)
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


def test_line_tax_sum_mismatch_is_rejected_atomically(client):
    _switch_to_general(client)
    product_a = ensure_test_product()
    product_b, _ = api_create_product(client, _headers())
    payload = _sale_invoice_payload(product_a, product_b, line_tax_b='5.00')
    response = _post_quick(client, payload)
    assert response.status_code == 422, response.text
    assert '行税额' in response.text or '行合计' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == 0


def test_single_line_purchase_with_explicit_line_tax_persists(client, db):
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    invoice_no = f'LINE-SINGLE-{uuid.uuid4().hex[:10].upper()}'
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
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00',
        }],
    }
    response = _post_quick(client, payload)
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    item = invoice.items[0]
    assert item.tax_amount_l1 == Decimal('13.00')
    assert item.amount_with_tax_l1 == Decimal('113.00')
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.items[0].tax_amount_l1 == Decimal('13.00')
    assert order.items[0].amount_with_tax_l1 == Decimal('113.00')


def test_single_line_purchase_tax_only_copies_normalized_line(client, db):
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-TAX-ONLY-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': '113.00', 'tax_amount': '13.00', 'tax_rate': '0.13',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '13.00',
        }],
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(
        Invoice.invoice_no == response.json()['data']['invoice_no']).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.items[0].tax_amount_l1 == Decimal('13.00')
    assert order.items[0].amount_with_tax_l1 == Decimal('113.00')


def test_line_tax_missing_does_not_rewrite_explicit_gross(client):
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-BAD-GROSS-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': '114.00', 'tax_amount': '13.00', 'tax_rate': '0.13',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'amount_with_tax': '114.00',
        }],
    })
    assert response.status_code == 422, response.text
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
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
             'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
            {'product_id': product_b, 'quantity': 2, 'unit_price': '50.00',
             'tax_rate': '0.06', 'tax_amount': '6.00', 'amount_with_tax': '106.00'},
        ],
    }


def _return_amounts(db):
    move = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return',
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, '采购退货未生成凭证'
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }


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

    returned = client.post(f'/api/purchases/{order_id}/return', headers=_headers(), json={
        'return_date': '2026-06-20', 'reason': '虚构部分退货',
        'items': [{'product_id': product_a, 'quantity': 1},
                  {'product_id': product_b, 'quantity': 1}],
    })
    assert returned.status_code == 200, returned.text
    amounts = _return_amounts(db)
    assert amounts['2202'] == (Decimal('166.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('150.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('16.00'))
    _, inv_a = _stock(db, order_id, product_a)
    _, inv_b = _stock(db, order_id, product_b)
    assert inv_a.total_value_l4 == Decimal('0.00')
    assert inv_b.total_value_l4 == Decimal('50.00')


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


def test_multi_line_sale_missing_line_tax_is_rejected(client):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, {

        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': f'LINE-SALE-BAD-{uuid.uuid4().hex[:10].upper()}',
        'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': '226.00', 'tax_amount': '26.00', 'tax_rate': '0.13',
        'counterparty_name': '虚构客户', 'seller_name': '本账本', 'buyer_name': '虚构客户',
        'issue_date': '2026-06-15', 'sale_order_action': 'auto_create',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
            {'product_id': product_b, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
        ],
    })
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
    assert updated.status_code == 422, updated.text
    assert '行税额' in updated.text
    assert before == {
        path: client.get(path, headers=_headers()).json()
        for path in ('/api/invoices', '/api/purchases', '/api/inventory', '/api/finance/journal/moves')
    }
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).one()
    assert all(item.tax_amount_l1 is not None for item in order.items)


def test_single_line_line_tax_mismatch_is_rejected(client):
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
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': [{
            'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '12.00', 'amount_with_tax': '113.00',
        }],
    }
    response = _post_quick(client, payload)
    assert response.status_code == 422, response.text
    assert '行税额' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == 0


def test_multi_line_cent_difference_is_rejected(client):
    """规格边界：Σ行与整票差 0.01 也必须拒绝，不静默吸收尾差。"""
    _switch_to_general(client)
    product_a = ensure_test_product()
    product_b, _ = api_create_product(client, _headers())
    payload = _sale_invoice_payload(product_a, product_b)
    payload['amount_with_tax'] = '219.01'
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, payload)
    assert response.status_code == 422, response.text
    assert '不平' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before


def test_duplicate_product_lines_are_rejected(client):
    """口径4：同一商品两行按票据异常拒绝，不静默合并。"""
    _switch_to_general(client)
    product_id = ensure_test_product()
    payload = _sale_invoice_payload(product_id, product_id)
    before = client.get('/api/invoices', headers=_headers()).json()['total']
    response = _post_quick(client, payload)
    assert response.status_code == 422, response.text
    assert '重复' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before
