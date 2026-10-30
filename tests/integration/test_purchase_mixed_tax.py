"""混合税率在缺少票面逐行税额时不得猜测入库成本或退货税额。"""
import uuid
from factories import api_create_product
from test_purchase_invoice_vat import _headers, _switch_to_general, _quick_purchase


def test_mixed_tax_ordinary_without_line_tax_is_rejected_atomically(client):
    _switch_to_general(client)
    a, _ = api_create_product(client, _headers())
    b, _ = api_create_product(client, _headers())
    before_invoices = client.get('/api/invoices', headers=_headers()).json()['total']
    before_moves = client.get('/api/finance/journal/moves', headers=_headers()).json()['total']
    before_inventory = client.get('/api/inventory', headers=_headers()).json()
    response = client.post('/api/invoices/quick', headers=_headers(), json={
        'invoice_no': f'MIX-{uuid.uuid4().hex[:10]}', 'direction': 'in',
        'invoice_type': 'ordinary', 'amount_with_tax': '214.00', 'tax_rate': '0.13',
        'tax_amount': '14.00', 'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '虚构本账本', 'issue_date': '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'items': [{'product_id': a, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.13'},
                  {'product_id': b, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.01'}],
    })
    assert response.status_code in (400, 422), response.text
    assert '逐行税额' in response.text
    assert client.get('/api/invoices', headers=_headers()).json()['total'] == before_invoices
    assert client.get('/api/finance/journal/moves', headers=_headers()).json()['total'] == before_moves
    assert client.get('/api/purchases', headers=_headers()).json()['total'] == 0
    assert client.get('/api/inventory', headers=_headers()).json() == before_inventory


def test_mixed_tax_special_partial_return_is_rejected_atomically(client):
    _switch_to_general(client)
    a, _ = api_create_product(client, _headers())
    b, _ = api_create_product(client, _headers())
    data = _quick_purchase(client, a, invoice_type='special', tax_rate='0.13',
        amount_with_tax='214.00', tax_amount='14.00', unit_price='100.00', payment_method='company',
        items=[{'product_id':a,'quantity':1,'unit_price':'100.00','tax_rate':'0.13'},
               {'product_id':b,'quantity':1,'unit_price':'100.00','tax_rate':'0.01'}])
    before_moves = client.get('/api/finance/journal/moves', headers=_headers()).json()['total']
    before_inventory = client.get('/api/inventory', headers=_headers()).json()
    response = client.post(f"/api/purchases/{data['related_order_id']}/return", headers=_headers(),
       json={'return_date':'2026-06-20','reason':'虚构退货','items':[{'product_id':a,'quantity':1}]})
    assert response.status_code in (400, 422), response.text
    assert '逐行税额' in response.text
    assert client.get('/api/finance/journal/moves', headers=_headers()).json()['total'] == before_moves
    assert client.get('/api/inventory', headers=_headers()).json() == before_inventory
