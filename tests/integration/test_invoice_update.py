"""发票更新：整票税率摘要可显式清空（#103）。"""
import uuid
from decimal import Decimal

from models import Invoice
from test_purchase_invoice_vat import _headers


def _create_manual_invoice(client, tax_rate='0.13'):
    response = client.post('/api/invoices', headers=_headers(), json={
        'invoice_no': f'UPD-SUMMARY-{uuid.uuid4().hex[:10]}',
        'direction': 'in',
        'invoice_type': 'ordinary',
        'tax_rate': tax_rate,
        'amount_without_tax': '100.00',
        'tax_amount': '13.00',
        'amount_with_tax': '113.00',
        'counterparty_name': '虚构供应商',
        'issue_date': '2026-06-15',
    })
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def test_tax_rate_summary_can_be_cleared_to_null(client, db):
    invoice_id = _create_manual_invoice(client)

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'tax_rate': None}, headers=_headers())

    assert response.status_code == 200, response.text
    assert response.json()['data']['tax_rate'] is None
    db.expire_all()
    assert db.get(Invoice, invoice_id).tax_rate_l1 is None


def test_tax_rate_summary_can_be_set_again(client, db):
    invoice_id = _create_manual_invoice(client, tax_rate=None)

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'tax_rate': '0.06'}, headers=_headers())

    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, invoice_id).tax_rate_l1 == Decimal('0.060')
