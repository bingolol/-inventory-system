"""发票更新：整票税率摘要可清空、行明细更正。"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import database
from factories import api_create_product
from models import Account, Invoice, OperationLog
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _create_manual_invoice(client, *, tax_rate='0.13', net='100.00',
                           tax='13.00', gross='113.00', invoice_no=None):
    """造一张存量无订单蓝票供更新用例使用。

    # 建票 API 不再接受无订单的蓝字发票，而这几条用例验证的是存量数据的
    修入口：「整票税率摘要」与「行明细更正」。已入账/已冲红发票的
    行更正本身也被锁（INVOICE_LINE_EDIT_LOCKED），所以直接落库造这张没订单、
    未入账的存量票，不经过建票 API。
    """
    db = database.SessionLocal()
    try:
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
    finally:
        db.close()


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
    invoice_id = _create_manual_invoice(client, tax_rate=initial_rate)

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'tax_rate': put_rate}, headers=_headers())

    assert response.status_code == 200, response.text
    assert response.json()['data']['tax_rate'] == (
        None if expected_rate is None else float(expected_rate))
    db.expire_all()
    assert db.get(Invoice, invoice_id).tax_rate_l1 == expected_rate


# ── 行明细更正 ────────────────────────────────────────

def test_line_edit_replaces_lines_keeps_header_and_writes_audit(client, db):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())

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


def test_line_edit_with_header_correction_validates_both_together(client, db):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = _line_items(product_a, product_b)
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
    assert sorted(item.tax_amount_l1 for item in invoice.items) == [
        Decimal('1.00'), Decimal('13.00')]


def test_line_edit_rejects_header_line_mismatch_atomically(client, db):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())

    response = client.put(
        f'/api/invoices/{invoice_id}',
        json={'items': _line_items(
            product_a, product_b, tax_b='5.00', gross_b='105.00')},
        headers=_headers(),
    )

    assert response.status_code == 422, response.text
    assert '不平' in response.text
    db.expire_all()
    invoice = db.get(Invoice, invoice_id)
    assert invoice.tax_amount_l1 == Decimal('19.00')
    assert invoice.items == []


def test_line_edit_rejects_missing_line_tax(client, db):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = _line_items(product_a, product_b)
    items[1].pop('tax_amount')

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'INVOICE_LINE_TAX_DETAIL_REQUIRED'
    db.expire_all()
    assert db.get(Invoice, invoice_id).items == []


def test_line_edit_allows_zero_tax_multi_line_without_line_tax(client, db):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='0.00', gross='200.00')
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
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    items = _line_items(product_a, product_b)
    items[1]['tax_rate'] = '0.05'

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'RULE_VIOLATION'
    db.expire_all()
    assert db.get(Invoice, invoice_id).items == []


def test_line_edit_rejects_duplicate_product_lines(client):
    invoice_id = _create_manual_invoice(
        client, tax_rate=None, net='200.00', tax='19.00', gross='219.00')
    product_id, _ = api_create_product(client, _headers())
    items = [
        {'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.13', 'tax_amount': '13.00', 'amount_with_tax': '113.00'},
        {'product_id': product_id, 'quantity': 1, 'unit_price': '100.00',
         'tax_rate': '0.06', 'tax_amount': '6.00', 'amount_with_tax': '106.00'},
    ]

    response = client.put(
        f'/api/invoices/{invoice_id}', json={'items': items}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()['error']['code'] == 'ORDER_DUPLICATE_PRODUCT'


def test_line_edit_rejects_posted_invoice(client, db):
    invoice_id, product_a, _ = _posted_purchase_invoice(client)
    before = [(item.tax_amount_l1, item.amount_with_tax_l1)
              for item in sorted(db.get(Invoice, invoice_id).items, key=lambda it: it.id)]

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
    db.expire_all()
    after = [(item.tax_amount_l1, item.amount_with_tax_l1)
             for item in sorted(db.get(Invoice, invoice_id).items, key=lambda it: it.id)]
    assert after == before


def test_unlinked_invoice_code_is_saved_and_zero_target_is_rejected(client, db):
    invoice_id = _create_manual_invoice(client)
    url = f"/api/invoices/{invoice_id}"
    saved = client.put(url, json={"invoice_code": "1234567890"}, headers=_headers())
    assert saved.status_code == 200, saved.text
    db.expire_all()
    assert db.get(Invoice, invoice_id).invoice_code == "1234567890"
    invalid = client.put(url, json={"related_order_type": "expense", "related_order_id": 0},
                         headers=_headers())
    assert invalid.status_code == 404, invalid.text
    assert invalid.json()["error"]["code"] == "ORDER_NOT_FOUND"
    db.expire_all()
    row = db.get(Invoice, invoice_id)
    assert (row.related_order_type, row.related_order_id) == (None, None)


def test_invoice_lines_and_first_link_are_saved_together_before_lock(client, db):
    from tests.integration.test_payable_source_split_488 import _expense

    product, _ = api_create_product(client, _headers())
    expense = _expense(client, amount="113.00", date_str="2026-06-15")
    invoice_id = _create_manual_invoice(client)
    url = f"/api/invoices/{invoice_id}"
    payload = {
        "related_order_type": "expense", "related_order_id": expense,
        "items": [{"product_id": product, "quantity": 1, "unit_price": "100.00",
                   "tax_rate": "0.13", "tax_amount": "13.00", "amount_with_tax": "113.00"}],
    }
    saved = client.put(url, json=payload, headers=_headers())
    assert saved.status_code == 200, saved.text
    again = client.put(url, json={"notes": "改写"}, headers=_headers())
    assert again.status_code == 409, again.text
    db.expire_all()
    row = db.get(Invoice, invoice_id)
    assert (row.related_order_type, row.related_order_id) == ("expense", expense)
    assert [(it.product_id, it.amount_with_tax_l1) for it in row.items] == [(product, Decimal("113.00"))]
    assert row.notes != "改写"
