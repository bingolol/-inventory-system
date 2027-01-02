"""Actual authorized HTTP wire fixture consumed by saleInvoice's frontend tests."""
import json
from pathlib import Path

from helpers import make_headers


def test_sale_invoice_derive_wire_contract(client):
    fixture = json.loads((Path(__file__).resolve().parents[2] /
                          'frontend/tests/support/sale-derive-wire.json').read_text(encoding='utf-8'))
    assert fixture['path'] == '/api/invoices/derive-amounts'
    for batch in fixture['batches']:
        data = client.post(fixture['path'], headers=make_headers(), json=batch['request'])
        assert data.status_code == 200, data.text
        assert data.json() == batch['response']
