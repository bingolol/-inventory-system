"""Real scoped HTTP evidence for order creation/edit and original bank read.

No application write or authority is mocked. The quick handler's existing
result dictionary is captured before declarative serialization, to compare
*every* old wire field, including the non-order asset/red branches.
"""
from copy import deepcopy
from decimal import Decimal

import pytest
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from factories import api_create_product, api_create_supplier
from routers import invoices
from schemas.invoice import QuickInvoiceReceiptOut
from schemas.bank_reconciliation import BankStatementReadOut
from tests.integration.test_report_trace_invoice_master_scope import _sale
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _scope, _snapshot,
)


@pytest.mark.integration
def test_actual_quick_order_receipts_and_asset_red_keep_complete_original_wire(client, db, monkeypatch):
    a = _scope(client)
    b = _another_book(client, a, 'named-quick')
    originals = []
    original = invoices._with_purchase_discrepancy

    def observe(out, db, invoice):
        returned = original(out, db, invoice)
        originals.append(returned)
        return returned

    monkeypatch.setattr(invoices, '_with_purchase_discrepancy', observe)
    http_receipts = []
    real_post = client.post

    def observe_post(url, *args, **kwargs):
        response = real_post(url, *args, **kwargs)
        if url == '/api/invoices/quick' and response.status_code == 200:
            http_receipts.append(response.json())
        return response

    monkeypatch.setattr(client, 'post', observe_post)
    sale = _sale(client, db, a, 'QUICK-SALE', Decimal('100.00'))
    assert len(originals) == 1
    sale_invoice, = http_receipts
    assert sale_invoice == jsonable_encoder(originals[0])
    assert sale_invoice['data']['id'] == sale['invoice_id']
    assert sale_invoice['sale_order_id'] == sale['order_id']
    saved_sale = _ok(client.get(f"/api/sales/{sale['order_id']}", headers=a))
    assert (saved_sale['id'], saved_sale['has_invoice'], saved_sale['source_type']) == (
        sale['order_id'], True, 'invoice')
    assert client.get(f"/api/sales/{sale['order_id']}", headers=b).status_code == 404
    # The actual POST is also exercised here directly, so all dynamic fields
    # can be compared to the handler's dictionary, not just a typed projection.
    supplier, _ = api_create_supplier(client, a, name='合成原供应商')
    product, _ = api_create_product(client, a, name='合成原采购商品', track_inventory=True)
    common = {
        'invoice_no': 'SYN-QUICK-PURCHASE', 'direction': 'in', 'invoice_type': 'ordinary',
        'amount_with_tax': '101.00', 'tax_amount': '1.00', 'tax_rate': '0.01',
        'counterparty_name': '合成原供应商', 'seller_name': '合成原供应商', 'buyer_name': '合成买方',
        'partner_id': supplier, 'issue_date': '2026-03-10', 'business_date': '2026-03-10',
        'certification_status': 'n_a', 'is_red_invoice': False,
        'items': [{'product_id': product, 'quantity': 1, 'unit_price': '100.00', 'tax_rate': '0.01',
                   'tax_amount': '1.00', 'amount_with_tax': '101.00'}],
    }
    purchase = _ok(client.post('/api/invoices/quick', headers=a, json={
        **common, 'purchase_order_action': 'auto_create', 'purpose': 'resale', 'payment_method': 'company',
    }))
    assert purchase == jsonable_encoder(originals[-1])
    assert purchase['data']['related_order_type'] == 'purchase_order'
    purchase_id = purchase['data']['related_order_id']
    saved_purchase = _ok(client.get(f'/api/purchases/{purchase_id}', headers=a))
    assert (saved_purchase['id'], saved_purchase['has_invoice'], saved_purchase['source_type']) == (
        purchase_id, True, 'invoice')
    assert client.get(f'/api/purchases/{purchase_id}', headers=b).status_code == 404
    assert 'sale_order_id' not in purchase
    asset = _ok(client.post('/api/invoices/quick', headers=a, json={
        **common, 'invoice_no': 'SYN-QUICK-ASSET',
        'fixed_asset': {'asset_code': 'SYN-ASSET', 'asset_name': '合成固定资产',
                        'salvage_rate': '0.05', 'useful_life': 60, 'start_date': '2026-03-10',
                        'depreciation_method': '年限平均法', 'payment_method': 'company',
                        'accumulated_depreciation': 0, 'status': '在用'},
    }))
    assert asset == jsonable_encoder(originals[-1])
    assert Decimal(asset['data']['fixed_asset']['original_value']) == Decimal('101.00')

    red = _ok(client.post('/api/invoices/quick', headers=a, json={
        'invoice_no': 'SYN-QUICK-RED', 'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': '-10.10', 'amount_without_tax': '-10.00', 'tax_amount': '-0.10',
        'tax_rate': '0.01', 'counterparty_name': sale['customer_name'],
        'seller_name': '合成原销方', 'buyer_name': sale['customer_name'], 'partner_id': sale['customer_id'],
        'issue_date': '2026-03-10', 'certification_status': 'n_a', 'is_red_invoice': True,
        'related_original_invoice_id': sale['invoice_id'], 'change_type': 'allowance',
        'change_date': '2026-03-10', 'items': [
            {'product_id': sale['product_id'], 'quantity': 0, 'unit_price': '100.00', 'tax_rate': '0.01',
             'amount_without_tax': '-10.00', 'tax_amount': '-0.10', 'amount_with_tax': '-10.10',
             'original_invoice_item_id': sale['item_id']}],
    }))
    assert red == jsonable_encoder(originals[-1])
    assert red['data']['is_red_invoice'] is True
    assert red['data']['related_original_invoice_id'] == sale['invoice_id']

    db.rollback()
    before = _snapshot(db.get_bind())
    for receipt, prefix, order_id in (
        (sale_invoice, 'sales', sale['order_id']),
        (purchase, 'purchases', purchase['data']['related_order_id']),
    ):
        # Actual raw command receipt (including variant metadata) survives the
        # typed response model and the route's actual unique relationship.
        assert QuickInvoiceReceiptOut.model_validate(receipt).model_dump(
            mode='json', by_alias=True, exclude_unset=True) == receipt
        iid = receipt['entity_id']
        assert iid == receipt['data']['id']
        invoice = _ok(client.get(f'/api/invoices/{iid}', headers=a))
        assert all(invoice[k] == receipt['data'][k] for k in (
            'id', 'invoice_no', 'direction', 'related_order_id', 'related_order_type', 'is_red_invoice'))
        order = _ok(client.get(f'/api/{prefix}/{order_id}', headers=a))
        assert order['id'] == order_id and order['order_no'] and order['status']
        assert order['source_type'] == 'invoice' and order['has_invoice'] is True
        for path in (f'/api/invoices/{iid}', f'/api/{prefix}/{order_id}'):
            denied = client.get(path, headers=b)
            assert denied.status_code == 404, denied.text
            assert receipt['data']['invoice_no'] not in denied.text
    db.rollback()
    assert _snapshot(db.get_bind()) == before


def test_typed_quick_identity_and_bank_null_values_are_not_coerced():
    data = {'id': 9, 'invoice_no': 'SYN', 'direction': 'in', 'related_order_type': None,
            'related_order_id': None, 'is_red_invoice': False, 'arbitrary_original': {'net': 7.0}}
    receipt = {'success': True, 'operation': 'create', 'entity_type': 'invoice', 'entity_id': 9,
               'summary': 'SYN', 'changes': {}, 'ai_hint': '', 'data': data}
    assert QuickInvoiceReceiptOut.model_validate(receipt).model_dump(
        mode='json', by_alias=True, exclude_unset=True) == receipt
    for key, value in [('id', '9'), ('direction', False), ('related_order_id', True), ('is_red_invoice', 'false')]:
        bad = deepcopy(receipt)
        bad['data'][key] = value
        with pytest.raises(ValidationError):
            QuickInvoiceReceiptOut.model_validate(bad)
        del bad['data'][key]
        with pytest.raises(ValidationError):
            QuickInvoiceReceiptOut.model_validate(bad)
    bank = dict(id=1, bank_account_id=2, period_start='2026-03-01', period_end='2026-03-31',
                opening_balance=None, closing_balance=0.0, basis_source_type=None, basis_source_detail=None,
                basis_confirmed=None, lines=[dict(id=3, transaction_date='2026-03-20',
                                                 amount=0.0, description=None, matched_tx_ids=None)])
    assert BankStatementReadOut.model_validate(bank).model_dump(mode='json') == bank
    for key, value in [('opening_balance', True), ('basis_confirmed', 'false'), ('period_end', False),
                      ('basis_source_detail', 1)]:
        bad = {**bank, key: value}
        with pytest.raises(ValidationError):
            BankStatementReadOut.model_validate(bad)
        del bad[key]
        with pytest.raises(ValidationError):
            BankStatementReadOut.model_validate(bad)


@pytest.mark.integration
def test_real_editable_historical_draft_scoped_get_has_actual_amounts_and_no_writes(client, db):
    # Existing suite's owned, unposted historical fixture is deliberately not
    # represented as a posted sale. The actual HTTP PUT supplies editable lines.
    from tests.integration.test_order_http_batch_contract_0e import _draft

    aid = _scope(client)
    other = _another_book(client, aid, 'named-edit')
    oid, pid, partner = _draft(db, client, 'sales')
    response = client.put(f'/api/sales/{oid}', headers=aid, json={
        'items': [{'product_id': pid, 'quantity': 2, 'gross_unit_price': '101.00', 'tax_rate': '0.01'}],
        'notes': '合成真实草稿备注', 'customer_id': partner,
    })
    _ok(response)
    db.rollback()
    before = _snapshot(db.get_bind())
    data = _ok(client.get(f'/api/sales/{oid}/edit', headers=aid))
    assert data['id'] == oid and data['status'] == 'pending' and data['can_edit'] is True
    assert data['customer_id'] == partner and data['customer_name']
    assert data['notes'] == '合成真实草稿备注'
    assert isinstance(data['customer_locked'], bool)
    assert data['line_lock_reason'] is None and isinstance(data['requires_tax_rate'], bool)
    item, = data['items']
    assert item['product_id'] == pid and item['product_name']
    assert item['quantity'] == 2
    assert Decimal(item['gross_unit_price']) == Decimal('101')
    assert Decimal(item['unit_price']) == Decimal('100')
    denied = client.get(f'/api/sales/{oid}/edit', headers=other)
    assert denied.status_code == 404, denied.text
    db.rollback()
    assert _snapshot(db.get_bind()) == before
