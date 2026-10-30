"""收件事实带行税额：多行含税采购上传→预演→执行，成本按行。"""
import uuid
from decimal import Decimal

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, PurchaseOrder, StockMove


def headers():
    return make_headers(operator='user', account_id=get_account_id())


def _upload(client, name):
    response = client.post(
        '/api/intakes/upload',
        files={'file': (name, b'%PDF-fictional-multi-line-' + name.encode(), 'application/pdf')},
        headers=headers(),
    )
    assert response.status_code == 200, response.text
    return response.json()['id']


def _prepare_multi_line_purchase(client, line_tax_b='6.00'):
    intake_id = _upload(client, '多行行税额.pdf')
    supplier_id, _ = api_create_supplier(client, headers(), name='虚构多行供应商')
    product_a, _ = api_create_product(client, headers())
    product_b, _ = api_create_product(client, headers())
    invoice_no = f'INTAKE-LINE-{uuid.uuid4().hex[:10]}'
    draft = client.patch(f'/api/intakes/{intake_id}', json={
        'invoice_no': invoice_no, 'direction': 'in', 'invoice_type': 'ordinary',
        'counterparty_name': '虚构多行供应商', 'issue_date': '2026-10-02',
        'tax_rate': '0.13', 'amount_with_tax': '219.00', 'tax_amount': '19.00',
    }, headers=headers())
    assert draft.status_code == 200, draft.text
    base = f'/api/intakes/{intake_id}/business'
    saved = client.patch(base + '/facts', json={'expected_revision': 0, 'changes': {
        'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': '2026-09-28',
        'delivery_completed': True, 'partner_id': supplier_id,
        'amount_with_tax': '219.00', 'tax_amount': '19.00',
        'input_tax_deducted': False, 'settlement': 'unpaid',
        'items': [
            {'product_id': product_a, 'quantity': 1, 'unit_price': '113.00',
             'tax_rate': '0.13', 'tax_amount': '13.00'},
            {'product_id': product_b, 'quantity': 2, 'unit_price': '53.00',
             'tax_rate': '0.06', 'tax_amount': line_tax_b},
        ],
    }}, headers=headers())
    assert saved.status_code == 200, saved.text
    return intake_id, invoice_no, product_a, product_b


def test_multi_line_intake_purchase_with_line_tax_executes(client, db):
    intake_id, invoice_no, product_a, product_b = _prepare_multi_line_purchase(client)
    base = f'/api/intakes/{intake_id}/business'
    preview = client.post(base + '/preview', headers=headers()).json()
    assert preview['status'] == 'previewed', preview.get('last_error')
    assert [line['value'] for line in preview['preview']['inventory_changes']] == ['113.00', '106.00']
    assert preview['preview']['vouchers'][0]['lines'][0]['debit'] == '219.00'
    executed = client.post(base + '/execute',
        json={'preview_token': preview['preview_token']}, headers=headers())
    assert executed.status_code == 200, executed.text
    assert executed.json()['status'] == 'executed', executed.json()

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    items = sorted(order.items, key=lambda item: item.id)
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in items] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('6.00'), Decimal('106.00')),
    ]
    assert order.total_price_l1 == Decimal('219.00')
    assert order.tax_amount_l1 == Decimal('19.00')
    inventories = {
        row.product_id: row.total_value_l4
        for row in db.query(Inventory).filter(Inventory.product_id.in_([product_a, product_b])).all()
    }
    assert inventories == {product_a: Decimal('113.00'), product_b: Decimal('106.00')}
    moves = {
        row.product_id: row.total_cost_l2
        for row in db.query(StockMove).filter(
            StockMove.source_type == 'purchase_order',
            StockMove.source_id == order.id,
        ).all()
    }
    assert moves == {product_a: Decimal('113.00'), product_b: Decimal('106.00')}


def test_line_tax_sum_mismatch_is_rejected_before_posting(client):
    intake_id, _, _, _ = _prepare_multi_line_purchase(client, line_tax_b='5.00')
    preview = client.post(f'/api/intakes/{intake_id}/business/preview', headers=headers()).json()
    assert preview['status'] == 'failed', preview
    assert preview['last_error']['code'] == 'INTAKE_LINE_TAX_CONFLICT'
    assert '行税额' in preview['last_error']['message']
    assert client.get('/api/invoices', headers=headers()).json()['total'] == 0
    assert client.get('/api/purchases', headers=headers()).json()['total'] == 0
