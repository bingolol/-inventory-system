"""#90 多行含税发票的行级税额端到端 6 组场景。

每组都经 API 落库后回读，断言精确到分：
1. 多行不同税率：逐行税额/含税按行税率落库，成本按行不含税，凭证三方一致。
2. 含税金额逐行反算：先经 /api/invoices/derive-amounts 得到行不含税，
   再以净额单价入账；入账接口不替调用方反算，不是按整票税额比例反推。
3. 单行多数量：行税额缺省时按口径11 用整票税额兜底，多数量不摊错。
4. 行金额含尾差：逐行税额各自 ROUND_HALF_UP 到分，尾差留在行内，
   不拿整票税额按未税占比反推。
5. 红字行：红字行保留原行税额/含税额，采购退货按原行金额冲回。
6. 跨行合计与整票税额一致：Σ行税额 ≠ 整票税额（差 0.01）即拒绝且无副作用。
"""
import uuid
from decimal import Decimal

from factories import api_create_product
from models import Invoice, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _post_quick(client, payload):
    return client.post('/api/invoices/quick', json=payload, headers=_headers())


def _invoice_no(prefix):
    return f'{prefix}-{uuid.uuid4().hex[:10].upper()}'


def _purchase_payload(invoice_no, items, *, invoice_type='special',
                      net='0.00', tax='0.00', gross='0.00'):
    return {

        # GT-D06：专票只有认证才抵扣；本组用例验证专票行税额分摊，按已认证专票录入
        "certification_status": 'certified' if invoice_type == 'special' else 'n_a',
        "certification_date": '2026-06-15' if invoice_type == 'special' else None,
        "is_red_invoice": False,
        'invoice_no': invoice_no,
        'direction': 'in',
        'invoice_type': invoice_type,
        'amount_without_tax': net,
        'amount_with_tax': gross,
        'tax_rate': None,
        'tax_amount': tax,
        'counterparty_name': '虚构供应商',
        'seller_name': '虚构供应商',
        'buyer_name': '本账本',
        'issue_date': '2026-06-15',
        "business_date": '2026-06-15',
        'purchase_order_action': 'auto_create',
        'payment_method': 'company',
        'items': items,
    }


def _line(product_id, quantity, unit_price, tax_rate, tax_amount, amount_with_tax=None):
    line = {
        'product_id': product_id,
        'quantity': quantity,
        'unit_price': unit_price,
        'tax_rate': tax_rate,
        'tax_amount': tax_amount,
    }
    if amount_with_tax is not None:
        line['amount_with_tax'] = amount_with_tax
    return line


def _order_amounts(db, order_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == 'purchase_order',
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,  # noqa: E712 — SQL 比较
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f'采购单 #{order_id} 未生成凭证'
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }


def _stock_rows(db, order_id):
    return {
        row.product_id: row for row in db.query(StockMove).filter(
            StockMove.source_type == 'purchase_order',
            StockMove.source_id == order_id,
        ).all()
    }


def test_scenario1_multi_line_mixed_rates_use_per_line_tax(client, db):
    """输入 3 行 13%/9%/1%；期望逐行税额 13.00/18.00/3.00，成本 100/200/300。"""
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(3)]
    invoice_no = _invoice_no('S90-1')
    response = _post_quick(client, _purchase_payload(
        invoice_no,
        [
            _line(products[0], 2, '50.00', '0.13', '13.00', '113.00'),
            _line(products[1], 1, '200.00', '0.09', '18.00', '218.00'),
            _line(products[2], 3, '100.00', '0.01', '3.00', '303.00'),
        ],
        net='600.00', tax='34.00', gross='634.00',
    ))
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    items = sorted(order.items, key=lambda item: item.id)
    assert [(i.tax_amount_l1, i.amount_with_tax_l1) for i in items] == [
        (Decimal('13.00'), Decimal('113.00')),
        (Decimal('18.00'), Decimal('218.00')),
        (Decimal('3.00'), Decimal('303.00')),
    ]
    assert sum(i.total_price_l1 for i in items) == Decimal('600.00')
    assert sum(i.tax_amount_l1 for i in items) == Decimal('34.00')
    assert sum(i.amount_with_tax_l1 for i in items) == Decimal('634.00')

    amounts = _order_amounts(db, order.id)
    assert amounts['1405'] == (Decimal('600.00'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('34.00'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('634.00'))
    moves = _stock_rows(db, order.id)
    assert [moves[p].total_cost_l2 for p in products] == [
        Decimal('100.00'), Decimal('200.00'), Decimal('300.00'),
    ]


def test_scenario2_gross_amount_backs_out_line_net_by_line_tax(client, db):
    """输入行含税 57.00/113.00、行税额 4.71/13.00；期望行不含税 52.29/100.00。

    整票税额 17.71 按未税占比反推会得到 6.08/11.63，与逐行反算 4.71/13.00 不同。
    """
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(2)]

    derived = client.post('/api/invoices/derive-amounts', headers=_headers(), json={
        'lines': [
            {'mode': '票面税额', 'amount_with_tax': '57.00', 'tax_amount': '4.71'},
            {'mode': '票面税额', 'amount_with_tax': '113.00', 'tax_amount': '13.00'},
        ],
    })
    assert derived.status_code == 200, derived.text
    results = derived.json()['results']
    assert [(Decimal(str(r['amount_without_tax'])), Decimal(str(r['tax_amount'])),
            Decimal(str(r['amount_with_tax']))) for r in results] == [
        (Decimal('52.29'), Decimal('4.71'), Decimal('57.00')),
        (Decimal('100.00'), Decimal('13.00'), Decimal('113.00')),
    ]

    invoice_no = _invoice_no('S90-2')
    response = _post_quick(client, _purchase_payload(
        invoice_no,
        [
            _line(products[0], 1, '52.29', '0.09', '4.71', '57.00'),
            _line(products[1], 2, '50.00', '0.13', '13.00', '113.00'),
        ],
        net='152.29', tax='17.71', gross='170.00',
    ))
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    items = sorted(invoice.items, key=lambda item: item.id)
    assert [(i.total_price_l1, i.tax_amount_l1, i.amount_with_tax_l1) for i in items] == [
        (Decimal('52.29'), Decimal('4.71'), Decimal('57.00')),
        (Decimal('100.00'), Decimal('13.00'), Decimal('113.00')),
    ]
    amounts = _order_amounts(db, invoice.related_order_id)
    assert amounts['1405'] == (Decimal('152.29'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('17.71'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('170.00'))


def test_scenario2_quick_endpoint_requires_net_unit_price(client, db):
    """入账接口要求净额单价：只给含税额/税额、缺 unit_price 时 422 且不落库。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    invoice_no = _invoice_no('S90-2B')
    payload = _purchase_payload(
        invoice_no,
        [{'product_id': product_id, 'quantity': 1, 'tax_rate': '0.09',
          'tax_amount': '4.71', 'amount_with_tax': '57.00'}],
        net='52.29', tax='4.71', gross='57.00',
    )
    before_invoices = db.query(Invoice).count()
    before_orders = db.query(PurchaseOrder).count()

    response = _post_quick(client, payload)
    assert response.status_code == 422, response.text
    db.expire_all()
    assert db.query(Invoice).count() == before_invoices
    assert db.query(PurchaseOrder).count() == before_orders


def test_scenario3_single_line_multi_quantity_uses_header_tax_fallback(client, db):
    """输入 1 行 7 件、单价 14.29、行税额缺省、整票税额 13.00；期望行税额 13.00。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    invoice_no = _invoice_no('S90-3')
    response = _post_quick(client, _purchase_payload(
        invoice_no,
        [_line(product_id, 7, '14.29', '0.13', None, '113.03')],
        net='100.03', tax='13.00', gross='113.03',
    ))
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    item = invoice.items[0]
    assert item.total_price_l1 == Decimal('100.03')
    assert item.tax_amount_l1 == Decimal('13.00')
    assert item.amount_with_tax_l1 == Decimal('113.03')
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == invoice.related_order_id).one()
    assert order.items[0].tax_amount_l1 == Decimal('13.00')
    assert order.items[0].amount_with_tax_l1 == Decimal('113.03')

    amounts = _order_amounts(db, order.id)
    assert amounts['1405'] == (Decimal('100.03'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('13.00'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('113.03'))
    assert _stock_rows(db, order.id)[product_id].total_cost_l2 == Decimal('100.03')


def test_scenario4_line_amount_tail_cents_stay_in_each_line(client, db):
    """输入行不含税 33.33/66.67，行税率 13%/1%；期望行税额 4.33/0.67。

    整票税额 5.00 若按未税占比反推会得到 1.67/3.33，与逐行计算不同。
    """
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(2)]
    invoice_no = _invoice_no('S90-4')
    response = _post_quick(client, _purchase_payload(
        invoice_no,
        [
            _line(products[0], 1, '33.33', '0.13', '4.33', '37.66'),
            _line(products[1], 1, '66.67', '0.01', '0.67', '67.34'),
        ],
        net='100.00', tax='5.00', gross='105.00',
    ))
    assert response.status_code == 200, response.text

    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    items = sorted(invoice.items, key=lambda item: item.id)
    assert [(i.total_price_l1, i.tax_amount_l1, i.amount_with_tax_l1) for i in items] == [
        (Decimal('33.33'), Decimal('4.33'), Decimal('37.66')),
        (Decimal('66.67'), Decimal('0.67'), Decimal('67.34')),
    ]
    assert sum(i.tax_amount_l1 for i in items) == Decimal('5.00')
    amounts = _order_amounts(db, invoice.related_order_id)
    assert amounts['1405'] == (Decimal('100.00'), Decimal('0.00'))
    assert amounts['222102'] == (Decimal('5.00'), Decimal('0.00'))
    assert amounts['2202'] == (Decimal('0.00'), Decimal('105.00'))


def test_scenario5_red_line_keeps_own_tax_and_cascades_original_cost(client, db):
    """输入 2 行原票（13%/1%），只红冲第 1 行；期望红字行 -100.00/-13.00/-113.00，
    退货凭证 1405 贷 100.00、222102 贷 13.00、2202 借 113.00。"""
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(2)]
    blue_no = _invoice_no('S90-5-BLUE')
    blue = _post_quick(client, _purchase_payload(
        blue_no,
        [
            _line(products[0], 1, '100.00', '0.13', '13.00', '113.00'),
            _line(products[1], 2, '100.00', '0.01', '2.00', '202.00'),
        ],
        net='300.00', tax='15.00', gross='315.00',
    ))
    assert blue.status_code == 200, blue.text
    original = db.query(Invoice).filter(Invoice.invoice_no == blue_no).one()
    original_items = sorted(original.items, key=lambda item: item.id)
    first = original_items[0]

    red_no = _invoice_no('S90-5-RED')
    red = _post_quick(client, {

        "certification_status": 'n_a',
        'invoice_no': red_no,
        'direction': 'in',
        'invoice_type': 'special',
        'amount_without_tax': '-100.00',
        'tax_amount': '-13.00',
        'amount_with_tax': '-113.00',
        'tax_rate': None,
        'counterparty_name': original.counterparty_name,
        'seller_name': original.seller_name or '',
        'buyer_name': original.buyer_name or '',
        'issue_date': '2026-06-20',
        'is_red_invoice': True,
        'related_original_invoice_id': original.id,
        'change_type': 'return',
        'change_date': '2026-06-20',
        'items': [{
            'product_id': first.product_id,
            'quantity': 1,
            'unit_price': str(first.unit_price_l1),
            'tax_rate': str(first.tax_rate_l1),
            'amount_without_tax': '-100.00',
            'tax_amount': '-13.00',
            'amount_with_tax': '-113.00',
            'original_invoice_item_id': first.id,
        }],
    })
    assert red.status_code == 200, red.text
    red_id = red.json()['data']['id']
    # 原进项专票已认证（GT-D06），红票进入人工核对；本用例验证核对通过后的级联凭证
    db.expire_all()
    red_invoice = db.get(Invoice, red_id)
    red_invoice.review_status_l1 = 'confirmed'
    red_invoice.review_reason_l1 = ''
    db.commit()
    db.expire_all()

    reversed_original = client.post(
        f'/api/invoices/{original.id}/reverse',
        json={'red_invoice_id': red_id, 'reason': '虚构部分红冲'},
        headers=_headers(),
    )
    assert reversed_original.status_code == 200, reversed_original.text
    db.expire_all()

    red_invoice = db.get(Invoice, red_id)
    red_item = red_invoice.items[0]
    assert (red_item.total_price_l1, red_item.tax_amount_l1,
            red_item.amount_with_tax_l1) == (
        Decimal('-100.00'), Decimal('-13.00'), Decimal('-113.00'))

    move = db.query(AccountMove).filter(
        AccountMove.move_type == 'purchase_return', AccountMove.source_type == 'invoice',
        AccountMove.source_id == red_id,
    ).one()
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    amounts = {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }
    assert amounts['2202'] == (Decimal('113.00'), Decimal('0.00'))
    assert amounts['1405'] == (Decimal('0.00'), Decimal('100.00'))
    assert amounts['222102'] == (Decimal('0.00'), Decimal('13.00'))
    reversal = db.query(StockMove).filter(
        StockMove.source_type == 'purchase_order_reversal',
        StockMove.source_id == red_id,
        StockMove.product_id == first.product_id,
    ).one()
    assert Decimal(str(reversal.total_cost_l2)) == Decimal('100.00')
    assert db.get(Invoice, original.id).is_reversed is False


def test_scenario6_cross_line_tax_total_must_equal_header(client, db):
    """输入 3 行税额 13.00/18.00/3.00 但整票税额 34.01；期望拒绝且无副作用。"""
    _switch_to_general(client)
    products = [api_create_product(client, _headers())[0] for _ in range(3)]
    before_invoices = db.query(Invoice).count()
    before_moves = db.query(StockMove).count()
    invoice_no = _invoice_no('S90-6')
    response = _post_quick(client, _purchase_payload(
        invoice_no,
        [
            _line(products[0], 2, '50.00', '0.13', '13.00', '113.00'),
            _line(products[1], 1, '200.00', '0.09', '18.00', '218.00'),
            _line(products[2], 3, '100.00', '0.01', '3.00', '303.00'),
        ],
        net='600.00', tax='34.01', gross='634.01',
    ))
    assert response.status_code == 422, response.text
    assert '不平' in response.text

    db.expire_all()
    assert db.query(Invoice).count() == before_invoices
    assert db.query(StockMove).count() == before_moves
