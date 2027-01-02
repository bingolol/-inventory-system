"""发票更新：整票税率摘要可清空、行明细更正。"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import database
from factories import api_create_product, api_create_supplier
from models import Account, Invoice, OperationLog, Expense
from helpers import get_account_id, make_headers
from workspace import get_test_run_id
from tests.integration.test_red_invoice_lines import _business_rows
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _create_manual_invoice(client, *, db, tax_rate='0.13', net='100.00',
                           tax='13.00', gross='113.00', invoice_no=None):
    """明确隔离的历史未关联蓝票样本；正式创建蓝票已要求真实建单/关联。

    只用调用方现成的独立历史/初始化 fixture 会话造存量事实，不使用实际应用
    SecureSession、不改权限、不另开数据库。实际更正及关联仍走真正 HTTP。
    """
    run_id = get_test_run_id()
    assert run_id
    health = client.get("/api/health")
    assert health.status_code == 200 and health.json()["test_run_id"] == run_id
    assert not isinstance(db, database.SecureSession)
    assert db.get_bind().url == database.get_engine().url
    assert not (db.new or db.dirty or db.deleted)
    invoice = Invoice(
        account_id=db.query(Account).one().id,
        invoice_no=invoice_no if invoice_no is not None else f'UPD-{uuid.uuid4().hex[:10].upper()}',
        direction='in', invoice_type='ordinary',
        tax_rate_l1=Decimal(tax_rate) if tax_rate else None,
        amount_without_tax_l1=Decimal(net),
        tax_amount_l1=Decimal(tax),
        amount_with_tax_l1=Decimal(gross),
        counterparty_name='虚构供应商', seller_name='虚构供应商', buyer_name='本账本',
        issue_date_l1=datetime(2026, 6, 15),
        certification_status_l3='n_a',
        change_type_l1='normal', is_red_invoice=False,
        review_status_l1='not_required',
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice.id


def _line_items(product_a, product_b, *, tax_b='6.00', gross_b='106.00'):
    return [
        {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
        {'product_id': product_b, 'quantity': 2, 'unit_price': '50.00',
         'tax_rate': '0.06', 'tax_amount': tax_b, 'amount_with_tax': gross_b},
    ]


def _posted_purchase_invoice(client):
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    supplier, _ = api_create_supplier(client, _headers(), name='虚构供应商')
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': f'UPD-POSTED-{uuid.uuid4().hex[:10]}',
        'direction': 'in', 'invoice_type': 'special',
        'amount_with_tax': '219.00', 'tax_amount': '19.00', 'tax_rate': None,
        'counterparty_name': '虚构供应商', 'seller_name': '虚构供应商',
        'buyer_name': '本账本', 'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create', 'payment_method': 'company',
        'purpose': 'resale', 'partner_id': supplier,
        'items': _line_items(product_a, product_b),
    }
    response = client.post('/api/invoices/quick', json=payload, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()['data']['id'], product_a, product_b


# ── 整票税率摘要 ──────────────────────────────────────

@pytest.mark.parametrize("initial_rate, put_rate, expected_rate", [
    pytest.param("0.13", None, None, id="可清空为null"),
    pytest.param(None, "0.06", Decimal("0.060"), id="可重新设定"),
])
def test_tax_rate_summary_round_trip(client, db, initial_rate, put_rate, expected_rate):
    """整票税率摘要两个方向都要通：能清成 null，也能从 null 重新设值。

    两档只有初始值与目标值不同，落库断言一致（响应回显 + DB 值）。
    """
    # Historical summary only; use the genuine actual single-rate amounts
    # for each case, and do not mutate the invoice amounts by editing summary.
    tax, gross = ("13.00", "113.00") if initial_rate else ("6.00", "106.00")
    invoice_id = _create_manual_invoice(client, db=db, tax_rate=initial_rate, tax=tax, gross=gross)
    # First authenticated read establishes the genuine test session before the
    # all-table baseline. The correction must not create/update membership.
    original = client.get(f'/api/invoices/{invoice_id}', headers=_headers())
    assert original.status_code == 200, original.text
    before = dict(_business_rows(db))

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'tax_rate': put_rate}, headers=_headers())

    assert response.status_code == 200, response.text
    assert response.json()['data']['tax_rate'] == (
        None if expected_rate is None else float(expected_rate))
    db.expire_all()
    stored = db.get(Invoice, invoice_id)
    assert stored.tax_rate_l1 == expected_rate
    assert stored.tax_amount_l1 == Decimal(tax) and stored.amount_with_tax_l1 == Decimal(gross)
    after = dict(_business_rows(db))
    assert {name for name in before if before[name] != after[name]} <= {"invoices", "audit_logs"}


# ── 行明细更正 ────────────────────────────────────────

def test_line_edit_replaces_lines_keeps_header_and_writes_audit(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    old_a, _ = api_create_product(client, _headers())
    old_b, _ = api_create_product(client, _headers())
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    initial = client.put(f'/api/invoices/{invoice_id}',
                         headers=_headers(), json={'items': _line_items(old_a, old_b)})
    assert initial.status_code == 200, initial.text
    db.expire_all()
    assert {row.product_id for row in db.get(Invoice, invoice_id).items} == {old_a, old_b}
    before = dict(_business_rows(db))

    response = client.put(
        f'/api/invoices/{invoice_id}',
        json={'items': _line_items(product_a, product_b)},
        headers=_headers(),
    )

    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.get(Invoice, invoice_id)
    assert invoice.amount_without_tax_l1 == Decimal('200.00')
    assert invoice.tax_amount_l1 == Decimal('19.00')
    assert invoice.amount_with_tax_l1 == Decimal('219.00')
    items = sorted(invoice.items, key=lambda item: item.id)
    assert [item.product_id for item in items] == [product_a, product_b]
    after = dict(_business_rows(db))
    assert {name for name in before if before[name] != after[name]} <= {"invoices", "invoice_items", "audit_logs"}
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in items] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('6.00'), Decimal('106.00')),
    ]
    log = db.query(OperationLog).filter(
        OperationLog.entity_type == 'invoice',
        OperationLog.entity_id == invoice_id,
        OperationLog.operation == 'update',
    ).order_by(OperationLog.id.desc()).first()
    assert log is not None
    assert '行明细' in log.detail
    assert '2 行' in log.detail
    assert f'商品{old_a}:' in log.detail and f'商品{product_a}:' in log.detail
    assert log.account_id == get_account_id()
    # An invalid second edit must retain the already-correct physical lines,
    # not clear them and then fail the new row operation.
    stable = _business_rows(db)
    rejected = client.put(f'/api/invoices/{invoice_id}', headers=_headers(),
                          json={'items': _line_items(product_a, product_b, tax_b='5.00', gross_b='105.00')})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()['error']['code'] == 'INVOICE_AMOUNTS_NOT_BALANCED'
    assert _business_rows(db) == stable


def test_line_edit_with_header_correction_validates_both_together(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    initial = client.put(f'/api/invoices/{invoice_id}', headers=_headers(),
                         json={'items': _line_items(product_a, product_b)})
    assert initial.status_code == 200, initial.text
    before = dict(_business_rows(db))
    items = _line_items(product_a, product_b)
    items[1]['tax_rate'] = '0.01'
    items[1]['tax_amount'] = '1.00'
    items[1]['amount_with_tax'] = '101.00'

    response = client.put(
        f'/api/invoices/{invoice_id}',
        json={
            'items': items,
            'amount_without_tax': '200.00',
            'tax_amount': '14.00',
            'amount_with_tax': '214.00',
        },
        headers=_headers(),
    )

    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.get(Invoice, invoice_id)
    assert invoice.tax_amount_l1 == Decimal('14.00')
    assert invoice.amount_with_tax_l1 == Decimal('214.00')
    after = dict(_business_rows(db))
    assert {name for name in before if before[name] != after[name]} <= {"invoices", "invoice_items", "audit_logs"}
    assert sorted(item.tax_amount_l1 for item in invoice.items) == [
        Decimal('1.00'), Decimal('13.00')]
    corrected = next(item for item in invoice.items if item.product_id == product_b)
    assert corrected.tax_rate_l1 == Decimal('0.01') and corrected.amount_with_tax_l1 == Decimal('101.00')


def test_line_edit_rejects_header_line_mismatch_atomically(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())

    physical_before = _business_rows(db)
    response = client.put(
        f'/api/invoices/{invoice_id}',
        json={'items': _line_items(
            product_a, product_b, tax_b='5.00', gross_b='105.00')},
        headers=_headers(),
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED"
    assert '不平' in response.text
    assert _business_rows(db) == physical_before
    db.expire_all()
    invoice = db.get(Invoice, invoice_id)
    assert invoice.tax_amount_l1 == Decimal('19.00')
    assert invoice.items == []


def test_line_edit_rejects_missing_line_tax(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = _line_items(product_a, product_b)
    items[1].pop('tax_amount')

    physical_before = _business_rows(db)
    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    assert _business_rows(db) == physical_before
    db.expire_all()
    assert db.get(Invoice, invoice_id).items == []


def test_line_edit_allows_zero_tax_multi_line_without_line_tax(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='0.00', gross='200.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = [
        {'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.00'},
        {'product_id': product_b, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.00'},
    ]

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 200, response.text
    db.expire_all()
    items = sorted(db.get(Invoice, invoice_id).items, key=lambda item: item.id)
    assert [(item.tax_amount_l1, item.amount_with_tax_l1) for item in items] == [
        (Decimal('0.00'), Decimal('100.00')),
        (Decimal('0.00'), Decimal('100.00')),
    ]


def test_line_edit_rejects_illegal_line_tax_rate(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = _line_items(product_a, product_b)
    items[1]['tax_rate'] = '0.05'

    physical_before = _business_rows(db)
    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'RULE_VIOLATION'
    assert _business_rows(db) == physical_before
    db.expire_all()
    assert db.get(Invoice, invoice_id).items == []


def test_line_edit_rejects_duplicate_product_lines(client, db):
    invoice_id = _create_manual_invoice(
        client, db=db, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_id, _ = api_create_product(client, _headers())
    items = [
        {'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
        {'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.06', 'tax_amount': '6.00', 'amount_with_tax': '106.00'},
    ]

    physical_before = _business_rows(db)
    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'ORDER_DUPLICATE_PRODUCT'

    assert _business_rows(db) == physical_before


def test_line_edit_rejects_posted_invoice(client, db):
    invoice_id, product_a, _ = _posted_purchase_invoice(client)
    before = [(item.tax_amount_l1, item.amount_with_tax_l1)
              for item in sorted(db.get(Invoice, invoice_id).items, key=lambda it: it.id)]

    physical_before = _business_rows(db)
    response = client.put(
        f'/api/invoices/{invoice_id}',
        json={'items': [{
            'product_id': product_a, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00',
        }]},
        headers=_headers(),
    )

    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_EDIT_LOCKED'
    assert _business_rows(db) == physical_before
    db.expire_all()
    after = [(item.tax_amount_l1, item.amount_with_tax_l1)
             for item in sorted(db.get(Invoice, invoice_id).items, key=lambda it: it.id)]
    assert after == before


def test_unlinked_invoice_code_is_saved_and_zero_target_is_rejected(client, db):
    invoice_id = _create_manual_invoice(client, db=db)
    url = f"/api/invoices/{invoice_id}"
    saved = client.put(url, json={"invoice_code": "1234567890"}, headers=_headers())
    assert saved.status_code == 200, saved.text
    db.expire_all()
    assert db.get(Invoice, invoice_id).invoice_code == "1234567890"
    physical = _business_rows(db)
    invalid = client.put(url, json={"related_order_type": "expense", "related_order_id": 0},
                         headers=_headers())
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _business_rows(db) == physical
    db.expire_all()
    row = db.get(Invoice, invoice_id)
    assert (row.related_order_type, row.related_order_id) == (None, None)


def test_invoice_lines_and_first_link_are_saved_together_before_lock(client, db):
    from tests.integration.test_payable_source_split_488 import _expense

    product, _ = api_create_product(client, _headers())
    expense = _expense(client, amount="113.00", date_str="2026-06-15")
    invoice_id = _create_manual_invoice(client, db=db)
    url = f"/api/invoices/{invoice_id}"
    original_expense = db.get(Expense, expense)
    assert original_expense.account_id == get_account_id() and original_expense.amount_l1 == Decimal('113.00')
    before = dict(_business_rows(db))
    payload = {
        "related_order_type": "expense", "related_order_id": expense,
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.13", "tax_amount": "13.00", "amount_with_tax": "113.00"}],
    }
    saved = client.put(url, json=payload, headers=_headers())
    assert saved.status_code == 200, saved.text
    booked = _business_rows(db)
    after = dict(booked)
    assert {name for name in before if before[name] != after[name]} <= {"invoices", "invoice_items", "audit_logs"}
    again = client.put(url, json={"notes": "改写"}, headers=_headers())
    assert again.status_code == 409, again.text
    assert again.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    assert _business_rows(db) == booked
    db.expire_all()
    row = db.get(Invoice, invoice_id)
    assert (row.related_order_type, row.related_order_id) == ("expense", expense)
    assert [(it.product_id, it.amount_with_tax_l1) for it in row.items] == [(product, Decimal("113.00"))]
    assert row.notes != "改写"



def test_historical_invoice_update_rejects_foreign_ledger_and_product(client, db):
    invoice_id = _create_manual_invoice(client, db=db)
    local, _ = api_create_product(client, _headers())
    other = client.post('/api/accounts', headers=_headers(), json={
        'name': '合成发票更正第二账本', 'code': 'INVOICE-EDIT-OTHER', 'type': 'company',
        'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
    })
    assert other.status_code == 200, other.text
    h_other = make_headers(account_id=other.json()['id'])
    foreign, _ = api_create_product(client, h_other)
    line = {'product_id': local, 'quantity': 1, 'unit_price': '100.00',
            'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'}
    url = f'/api/invoices/{invoice_id}'
    before = _business_rows(db)
    wrong_ledger = client.put(url, headers=h_other, json={'items': [line]})
    assert wrong_ledger.status_code == 404, wrong_ledger.text
    assert wrong_ledger.json()['error']['code'] == 'INVOICE_NOT_FOUND'
    assert _business_rows(db) == before
    wrong_product = client.put(url, headers=_headers(), json={'items': [dict(line, product_id=foreign)]})
    assert wrong_product.status_code == 422, wrong_product.text
    assert wrong_product.json()['error']['code'] == 'VALIDATION_ERROR'
    assert '当前账套' in wrong_product.text
    assert _business_rows(db) == before
    correct = client.put(url, headers=_headers(), json={'items': [line]})
    assert correct.status_code == 200, correct.text
    db.expire_all()
    row = db.get(Invoice, invoice_id)
    actual, = row.items
    assert row.account_id == get_account_id() and actual.product_id == local
    assert actual.tax_amount_l1 == Decimal('13.00') and actual.amount_with_tax_l1 == Decimal('113.00')
