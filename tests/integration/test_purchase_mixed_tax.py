"""多行含税采购/退货在缺少票面逐行税额时不得猜测成本或税额。"""
import uuid

import pytest
from decimal import Decimal

from factories import api_create_product
from models import PurchaseOrder
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general, _quick_purchase


def _snapshot(client, paths):
    return {path: client.get(path, headers=_headers()).json() for path in paths}


@pytest.mark.parametrize("rates, prices, amount_with_tax, tax_amount, prefix, expected_status", [
    pytest.param(['0.13', '0.01'], ['100.00', '100.00'], '214.00', '14.00', 'MIX', 422,
                 id="混合税率两行"),
    pytest.param(['0.13', '0.13', '0.13'], ['464.20', '1504.73', '91.04'],
                 '2327.77', '267.80', 'SAME', 422, id="同税率三行"),
])
def test_multi_line_ordinary_without_line_tax_is_rejected_atomically(
        client, rates, prices, amount_with_tax, tax_amount, prefix, expected_status):
    """多行含税普票缺票面逐行税额 → 整单拒绝，且不落任何一侧数据。

    混合税率与同税率都走同一条守卫（多行 + 无逐行税额），
    只换行数与税率组合；两例都钉住「原子性」（快照前后一致）。
    """
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in rates]
    before = _snapshot(client, ('/api/invoices', '/api/purchases',
                                '/api/inventory', '/api/finance/journal/moves'))
    response = client.post('/api/invoices/quick', headers=_headers(), json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': f'{prefix}-{uuid.uuid4().hex[:10]}', 'direction': 'in',
        'invoice_type': 'ordinary', 'amount_with_tax': amount_with_tax, 'tax_rate': '0.13',
        'tax_amount': tax_amount, 'counterparty_name': '虚构供应商',
        'seller_name': '虚构供应商',
        'buyer_name': '虚构本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': pid, 'quantity': 1, 'unit_price': price, 'tax_rate': rate}
                  for pid, price, rate in zip(products, prices, rates)],
    })
    assert response.status_code == expected_status, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    assert '逐行税额' in response.text
    assert before == _snapshot(client, before)


def test_same_rate_special_multi_line_purchase_is_rejected_atomically(client):
    _switch_to_general(client)
    a, _ = api_create_product(client, _headers())
    b, _ = api_create_product(client, _headers())
    before = _snapshot(client, ('/api/invoices', '/api/purchases', '/api/inventory', '/api/finance/journal/moves'))
    response = client.post('/api/invoices/quick', headers=_headers(), json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': f'SPEC-{uuid.uuid4().hex[:10]}', 'direction': 'in',
        'invoice_type': 'special', 'amount_with_tax': '226.00', 'tax_rate': '0.13',
        'tax_amount': '26.00', 'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '虚构本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': pid, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'}
                  for pid in (a, b)],
    })
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    assert '逐行税额' in response.text
    assert before == _snapshot(client, before)


def test_legacy_multi_line_taxed_return_is_rejected_atomically(client, db):
    _switch_to_general(client)
    a, _ = api_create_product(client, _headers())
    b, _ = api_create_product(client, _headers())
    data = _quick_purchase(client, a, invoice_type='special', tax_rate='0.00',
        amount_with_tax='200.00', tax_amount='0.00', unit_price='100.00', payment_method='company',
        items=[{'product_id': pid, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.00'}
               for pid in (a, b)])
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == data['related_order_id']).one()
    db.load_history(
        (order, {"tax_amount_l1": Decimal("14.00")}),
        *((item, {"tax_amount_l1": None, "amount_with_tax_l1": None}) for item in order.items),
    )
    before = _snapshot(client, ('/api/inventory', '/api/finance/journal/moves'))
    response = client.post(f"/api/purchases/{order.id}/return", headers=_headers(),
        json={'return_date': '2026-06-20', 'reason': '虚构退货',
              'items': [{'product_id': a, 'quantity': 1}]})
    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'PURCHASE_LINE_TAX_DETAIL_REQUIRED'
    assert '逐行税额' in response.text
    assert before == _snapshot(client, before)
