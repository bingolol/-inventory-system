"""#104 多数量行部分退货累计分摊尾差。"""
import uuid
from decimal import Decimal

from factories import api_create_product
from models import ReturnAllocation
from test_invoice_line_tax import _seed_stock
from test_purchase_invoice_vat import _headers, _switch_to_general


def _post_quick(client, payload):
    return client.post('/api/invoices/quick', json=payload, headers=_headers())


def test_purchase_return_cumulative_tail_closes_exactly(client, db):
    _switch_to_general(client)
    product = api_create_product(client, _headers())[0]
    created = _post_quick(client, {
        'invoice_no': f'TAIL-{uuid.uuid4().hex[:10]}', 'direction': 'in',
        'invoice_type': 'special', 'amount_with_tax': '113.00',
        'tax_rate': None, 'tax_amount': '13.00',
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': product, 'quantity': 3,
                   'unit_price': '33.333333', 'tax_rate': '0.13',
                   'tax_amount': '13.00', 'amount_with_tax': '113.00'}],
    })
    assert created.status_code == 200, created.text
    order_id = created.json()['data']['related_order_id']

    for _ in range(3):
        response = client.post(
            f'/api/purchases/{order_id}/return', headers=_headers(),
            json={'return_date': '2026-06-20', 'reason': '分次退货',
                  'items': [{'product_id': product, 'quantity': 1}]})
        assert response.status_code == 200, response.text

    db.expire_all()
    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'purchase_order',
        ReturnAllocation.order_id == order_id,
        ReturnAllocation.product_id == product,
    ).order_by(ReturnAllocation.id).all()
    assert [row.current_cost for row in allocations] == [
        Decimal('33.33'), Decimal('33.34'), Decimal('33.33')]
    assert sum(row.current_cost for row in allocations) == Decimal('100.00')
    assert [row.current_tax for row in allocations] == [
        Decimal('4.33'), Decimal('4.34'), Decimal('4.33')]
    assert sum(row.current_tax for row in allocations) == Decimal('13.00')


def test_sale_return_cost_traces_locked_cost_and_closes(client, db):
    _switch_to_general(client)
    product = api_create_product(client, _headers())[0]
    _seed_stock(product, quantity=100, unit_cost='50.00')
    created = _post_quick(client, {
        'invoice_no': f'SALE-TAIL-{uuid.uuid4().hex[:10]}', 'direction': 'out',
        'invoice_type': 'ordinary', 'amount_with_tax': '113.00',
        'tax_rate': '0.13', 'tax_amount': '13.00',
        'counterparty_name': '虚构客户', 'seller_name': '本账本',
        'buyer_name': '虚构客户', 'issue_date': '2026-06-15',
        'sale_order_action': 'auto_create',
        'items': [{'product_id': product, 'quantity': 3,
                   'unit_price': '33.333333', 'tax_rate': '0.13',
                   'tax_amount': '13.00', 'amount_with_tax': '113.00'}],
    })
    assert created.status_code == 200, created.text
    order_id = created.json()['data']['related_order_id']

    for _ in range(3):
        response = client.post(
            f'/api/sales/{order_id}/return', headers=_headers(),
            json={'return_date': '2026-06-20', 'reason': '分次退货',
                  'items': [{'product_id': product, 'quantity': 1}]})
        assert response.status_code == 200, response.text

    db.expire_all()
    allocations = db.query(ReturnAllocation).filter(
        ReturnAllocation.order_type == 'sale_order',
        ReturnAllocation.order_id == order_id,
        ReturnAllocation.product_id == product,
    ).order_by(ReturnAllocation.id).all()
    assert [row.current_cost for row in allocations] == [
        Decimal('50.00'), Decimal('50.00'), Decimal('50.00')]
    assert sum(row.current_cost for row in allocations) == Decimal('150.00')
    assert all(row.basis_json['cost_source'] == 'locked_sale_cost'
               for row in allocations)
