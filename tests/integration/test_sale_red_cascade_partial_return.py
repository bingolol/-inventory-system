"""#181 复现：销售多行红字冲减应收是否等于红字行价税合计之和。

三条路径分别取证：

1. test_multi_line_red_with_lines_writes_off_red_gross
   多行红字票（带行明细，不同税率、不同行金额）→ 走 commands/orders/_red_cascade.py，
   逐行取红票行净额/税额/含税，应收应等于 Σ价税合计。

2. test_no_line_red_single_line_after_partial_return_requires_explicit_rows
   单行蓝票 → 部分退货 → 无行红字更正票（原票只有 1 行，红票登记为已确认）。
   现行正式冲销不从余量猜原票行，明确拒绝；原账务、原单和库存均不改。
   test_explicit_line_red_after_partial_return_writes_off_red_gross
   等额真实红票明确原蓝票行和剩余两件后，按实际价税合计 226.00 冲减应收。

3. test_no_line_red_multi_line_original_is_blocked_by_review_gate
   多行蓝票 + 无行红字票：services/red_invoice.prepare_red_invoice 对
   "原票多行 + 红票无行明细" 一律置 review=pending；而更新红票确认时要求
   "按原票行补录逐行明细"，冲红又被 pending 拦截。因此多行无行路径当前不可达，
   只能留作证据，不能当作金额缺陷的可复现入口。

数值约定：unit_price 为不含税单价；行不含税 = quantity × unit_price；税额按税率；
价税合计 = 不含税 + 税额。
"""
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func

from database import SessionLocal, set_maintenance_mode
from factories import api_create_customer, api_create_product
from helpers import get_account_id
from models import Invoice
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general


def _seed_stock(product_id, quantity=100, unit_cost='50.00'):
    set_maintenance_mode(True)
    session = SessionLocal()
    try:
        from tests.factories import seed_resale_purchase
        seed_resale_purchase(session, get_account_id(), product_id, quantity, unit_cost)
        session.commit()
    finally:
        session.close()
        set_maintenance_mode(False)


def _quick_sale_multi_line(client, db, lines, *, invoice_date='2026-06-15',
                           invoice_type='special'):
    """lines: [(product_id, quantity, unit_price, tax_rate)]"""
    items = []
    total_net = Decimal('0')
    total_tax = Decimal('0')
    for product_id, quantity, unit_price, tax_rate in lines:
        net = (Decimal(str(unit_price)) * quantity).quantize(Decimal('0.01'))
        tax = (net * Decimal(str(tax_rate))).quantize(Decimal('0.01'))
        items.append({
            'product_id': product_id, 'quantity': quantity,
            'unit_price': str(unit_price), 'tax_rate': str(tax_rate),
            'tax_amount': str(tax), 'amount_with_tax': str(net + tax),
        })
        total_net += net
        total_tax += tax
    invoice_no = f'S181-BLUE-{uuid.uuid4().hex[:10].upper()}'
    customer_id, _ = api_create_customer(client, _headers(), name='虚构客户')
    response = client.post('/api/invoices/quick', headers=_headers(), json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'out', 'invoice_type': invoice_type,
        'amount_with_tax': str(total_net + total_tax),
        'tax_rate': None, 'tax_amount': str(total_tax),
        'counterparty_name': '虚构客户', 'seller_name': '本账本',
        'buyer_name': '虚构客户', 'issue_date': invoice_date,
        "business_date": invoice_date,
        'sale_order_action': 'auto_create', 'partner_id': customer_id,
        'items': items,
    })
    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    return invoice, invoice.related_order_id


def _partial_return(client, order_id, items, *, return_date='2026-06-18'):
    response = client.post(f'/api/sales/{order_id}/return', headers=_headers(), json={
        'return_date': return_date, 'reason': '部分退货（#181 前置）',
        'idempotency_key': uuid.uuid4().hex,
        'items': [{'product_id': pid, 'quantity': qty} for pid, qty in items]})
    assert response.status_code == 200, response.text


def _multi_line_red_with_lines(client, db, original, rows, *,
                               change_type='return', change_date='2026-06-20'):
    """rows: [(原始蓝票行序号, 数量, 净额, 税额, 含税)]，金额为负数票面值。"""
    original_items = sorted(original.items, key=lambda item: item.id)
    items = []
    for index, quantity, net, tax, gross in rows:
        item = original_items[index]
        items.append({
            'product_id': item.product_id,
            'quantity': quantity,
            'unit_price': str(item.unit_price_l1),
            'tax_rate': str(item.tax_rate_l1),
            'amount_without_tax': str(net),
            'tax_amount': str(tax),
            'amount_with_tax': str(gross),
            'original_invoice_item_id': item.id,
        })
    return _post_red(client, db, original, items, change_type=change_type,
                     change_date=change_date)


def _post_red(client, db, original, items, *, change_type='return',
              change_date='2026-06-20'):
    net = sum(Decimal(str(it.get('amount_without_tax', '0'))) for it in items)
    tax = sum(Decimal(str(it.get('tax_amount', '0'))) for it in items)
    gross = sum(Decimal(str(it.get('amount_with_tax', '0'))) for it in items)
    invoice_no = f'S181-RED-{uuid.uuid4().hex[:10].upper()}'
    payload = {

        "certification_status": 'n_a',
        'invoice_no': invoice_no,
        'direction': original.direction, 'invoice_type': original.invoice_type,
        'amount_with_tax': str(gross), 'amount_without_tax': str(net),
        'tax_rate': None, 'tax_amount': str(tax),
        'counterparty_name': original.counterparty_name,
        'seller_name': original.seller_name or '',
        'buyer_name': original.buyer_name or '',
        'issue_date': change_date,
        'is_red_invoice': True,
        'related_original_invoice_id': original.id,
        'change_type': change_type,
        'change_date': change_date,
        'items': items,
    }
    # 带行明细的红票必须走 quick 入口（/api/invoices 的创建口径不接受行明细）
    response = client.post('/api/invoices/quick', headers=_headers(), json=payload)
    assert response.status_code == 200, response.text
    red_id = response.json()['data']['id']
    db.expire_all()
    return db.get(Invoice, red_id)


def _no_line_red_correction(client, db, original, *, net, tax, gross,
                            issue_date='2026-06-20'):
    invoice_no = f'S181-RED-{uuid.uuid4().hex[:10].upper()}'
    response = client.post('/api/invoices', headers=_headers(), json={
        "certification_status": 'n_a',
        'invoice_no': invoice_no,
        'direction': original.direction, 'invoice_type': original.invoice_type,
        'amount_without_tax': str(-net), 'tax_amount': str(-tax),
        'amount_with_tax': str(-gross), 'tax_rate': None,
        'counterparty_name': original.counterparty_name,
        'seller_name': original.seller_name or '',
        'buyer_name': original.buyer_name or '',
        'issue_date': issue_date,
        'is_red_invoice': True,
        'related_original_invoice_id': original.id,
        'change_type': 'correction',
    })
    assert response.status_code == 200, response.text
    red_id = response.json()['data']['id']
    db.expire_all()
    return db.get(Invoice, red_id)


def _reverse(client, original_id, red_id):
    return client.post(
        f'/api/invoices/{original_id}/reverse',
        json={'red_invoice_id': red_id, 'reason': '剩余部分红冲'},
        headers=_headers())


def _max_move_id(db):
    return db.query(func.max(AccountMove.id)).scalar() or 0


def _red_cascade_moves_after(db, move_id):
    """红票级联凭证走发票族：source_model=invoice、source_id=红票 id（#337）。"""
    return db.query(AccountMove).filter(
        AccountMove.source_type == 'invoice',
        AccountMove.id > move_id,
    ).all()


def _move_amounts(db, move):
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id).all()
    return {code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows}


def _only_move(db, before):
    moves = _red_cascade_moves_after(db, before)
    assert len(moves) == 1, [(m.id, m.source_type, m.source_id) for m in moves]
    return moves[0]


def test_multi_line_red_with_lines_writes_off_red_gross(client, db):
    """路径一：多行红字票带行明细，应收冲减 = 各行价税合计之和。"""
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    product_c, _ = api_create_product(client, _headers())
    for pid in (product_a, product_b, product_c):
        _seed_stock(pid)

    blue, _ = _quick_sale_multi_line(client, db, [
        (product_a, 3, '100.00', '0.13'),   # 300.00 / 39.00 / 339.00
        (product_b, 2, '80.00', '0.06'),    # 160.00 /  9.60 / 169.60
        (product_c, 4, '25.00', '0.09'),    # 100.00 /  9.00 / 109.00
    ])
    assert blue.amount_with_tax_l1 == Decimal('617.60'), blue.amount_with_tax_l1

    red = _multi_line_red_with_lines(client, db, blue, [
        (0, 1, '-100.00', '-13.00', '-113.00'),
        (1, 1, '-80.00', '-4.80', '-84.80'),
        (2, 2, '-50.00', '-4.50', '-54.50'),
    ])
    assert red.review_status_l1 == 'confirmed', red.review_status_l1

    before = _max_move_id(db)
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    move = _only_move(db, before)
    amounts = _move_amounts(db, move)

    # 红票级联凭证的来源是红票本身：发票族类型 + 红票 id，查得回红票（#337）
    assert move.source_type == 'invoice', (move.source_type, move.source_id)
    assert move.source_id == red.id, (move.source_type, move.source_id)
    assert move.move_type == 'sale_return'

    assert amounts['1122'] == (Decimal('0'), Decimal('252.30')), amounts['1122']
    assert amounts['6001'] == (Decimal('230.00'), Decimal('0')), amounts['6001']
    assert amounts['222101'] == (Decimal('22.30'), Decimal('0')), amounts['222101']


def test_no_line_red_single_line_after_partial_return_requires_explicit_rows(client, db):
    """部分退货后无行红票虽然可登记，不可推断原行或剩余数量直接冲销。"""
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    _seed_stock(product_a)

    blue, order_id = _quick_sale_multi_line(client, db, [
        (product_a, 3, '100.00', '0.13'),   # 300.00 / 39.00 / 339.00
    ])
    _partial_return(client, order_id, [(product_a, 1)])

    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('200.00'), tax=Decimal('26.00'), gross=Decimal('226.00'))
    assert red.review_status_l1 == 'confirmed', red.review_status_l1

    from tests.integration.test_ledger_identity import _physical_snapshot
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 422, response.text
    error = response.json()['error']
    assert error['code'] == 'VALIDATION_ERROR'
    assert '不能猜原商品/剩余数量或重复冲回' in error['data']['details'], response.text
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    assert db.get(Invoice, red.id).booked_date_l1 is None


def test_explicit_line_red_after_partial_return_writes_off_red_gross(client, db):
    """同一单行蓝票已退一件，再按实际原票行退剩余两件，价税合计冲减226。"""
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    _seed_stock(product_a)

    blue, order_id = _quick_sale_multi_line(client, db, [
        (product_a, 3, '100.00', '0.13'),   # 300.00 / 39.00 / 339.00
    ])
    _partial_return(client, order_id, [(product_a, 1)])

    red = _multi_line_red_with_lines(client, db, blue, [
        (0, 2, '-200.00', '-26.00', '-226.00'),
    ], change_type='correction')
    assert len(red.items) == 1
    assert red.items[0].original_invoice_item_id == blue.items[0].id
    assert abs(red.items[0].quantity_l1) == 2
    assert red.amount_with_tax_l1 == Decimal('-226.00')
    assert red.review_status_l1 == 'confirmed', red.review_status_l1

    before = _max_move_id(db)
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    move = _only_move(db, before)
    amounts = _move_amounts(db, move)

    # 明确红票原行 + 部分退货分支同样写红票来源（#337）
    assert move.source_type == 'invoice', (move.source_type, move.source_id)
    assert move.source_id == red.id, (move.source_type, move.source_id)
    assert move.move_type == 'sale_return'

    assert amounts['1122'] == (Decimal('0'), Decimal('226.00')), amounts['1122']
    assert amounts['6001'] == (Decimal('200.00'), Decimal('0')), amounts['6001']
    assert amounts['222101'] == (Decimal('26.00'), Decimal('0')), amounts['222101']
    assert move.date_l1 == red.booked_date_l1, (
        f'红票级联日期应取 booked_date={red.booked_date_l1}，实际 {move.date_l1}')


def test_no_line_red_multi_line_original_is_blocked_by_review_gate(client, db):
    """路径三：多行原票 + 无行红字票被审核门禁拦住，当前不可达（证据）。"""
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    product_b, _ = api_create_product(client, _headers())
    for pid in (product_a, product_b):
        _seed_stock(pid)

    blue, order_id = _quick_sale_multi_line(client, db, [
        (product_a, 3, '100.00', '0.13'),
        (product_b, 2, '80.00', '0.06'),
    ])
    _partial_return(client, order_id, [(product_a, 1)])

    red = _no_line_red_correction(
        client, db, blue,
        net=Decimal('260.00'), tax=Decimal('30.80'), gross=Decimal('290.80'))
    assert red.review_status_l1 == 'pending', red.review_status_l1
    assert '多行' in (red.review_reason_l1 or ''), red.review_reason_l1

    response = _reverse(client, blue.id, red.id)
    assert response.status_code in (400, 409, 422), response.text
    assert response.json()['error']['code'] == 'RED_INVOICE_REVIEW_REQUIRED', response.text


def test_revenue_invoice_facts_cover_red_voucher_lines(client, db):
    """红票凭证行按发票族键覆盖到红票（#337）：revenue_invoice_facts 反查键回归。

    红票冲销后红票级联凭证 source=(invoice, 红票 id)；带销售单关联的红票进
    facts 查询后，凭证行覆盖定位必须用发票族反查——键换回 sale_return 会
    查空（红票级联凭证的写入口径已退役）。
    """
    _switch_to_general(client)
    product_a, _ = api_create_product(client, _headers())
    _seed_stock(product_a)

    blue, order_id = _quick_sale_multi_line(client, db, [
        (product_a, 3, '100.00', '0.13'),
    ])
    red = _multi_line_red_with_lines(client, db, blue, [
        (0, 3, '-300.00', '-39.00', '-339.00'),
    ])
    assert red.review_status_l1 == 'confirmed', red.review_status_l1
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()

    # 生产红票创建不带订单关联（related_order_* 为空，不进 facts 查询集合）；
    # 本用例钉覆盖定位的反查键，补上关联模拟带关联的红票。
    db.load_history((red, {"related_order_type": "sale_order", "related_order_id": order_id}))
    db.expire_all()

    from crud.finance._snapshot import LedgerSnapshot
    from services.report_facts import FactRequest
    from services.report_trace import SnapshotFactSource

    account_id = get_account_id()
    end_dt = datetime(2026, 6, 30, 23, 59, 59)
    sn = LedgerSnapshot(db, account_id, bs_cutoff=end_dt,
                        period_start=datetime(2026, 6, 1),
                        period_end=end_dt)
    source = SnapshotFactSource(db, sn, account_id)
    bundle = source.load(FactRequest(
        statement='income_statement', line_no=1, column='cumulative_amount',
        start=datetime(2026, 6, 1), end=end_dt, want_revenue_invoices=True))
    facts = bundle.revenue_invoices
    by_id = {fact.invoice_id: fact for fact in facts}
    assert by_id[red.id].covered_aml_ids, '红票级联凭证行应按发票族键覆盖到红票'
    assert by_id[blue.id].covered_aml_ids, '蓝票销售凭证行应照常覆盖'
