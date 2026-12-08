"""P1-1：销售单编辑只改数量/单价时，行税率必须沿用原值且金额重算。

回归的是真实浏览器冒烟里的「字段“税率”为必填项」：前端编辑保存不回传 tax_rate，
后端更新路径此前复用新建 schema（tax_rate 必填）导致整单 422。
"""
import uuid
from decimal import Decimal

from factories import ensure_test_product
from models import Invoice, SaleItem, SaleOrder
from tests.integration.test_purchase_invoice_vat import _headers


def _seed_stock(product_id, quantity=100, unit_cost='50.00'):
    from commands.base import dispatch
    from commands.product_commands import AdjustInventory
    from database import SessionLocal, set_maintenance_mode
    from helpers import get_account_id

    set_maintenance_mode(True)
    session = SessionLocal()
    try:
        dispatch(AdjustInventory(
            account_id=get_account_id(), product_id=product_id,
            quantity=quantity, adjust_date='2026-01-01',
            reason='测试初始化库存', unit_cost=float(unit_cost),
            gain_account_code='6601', operator="test"), session)
        session.commit()
    finally:
        session.close()
        set_maintenance_mode(False)


def _sale_order(client, db, *, quantity=3, unit_price='100.00', tax_rate='0.13',
                legacy=True):
    """造一张可编辑的销售单。

    invoice 驱动的销售单行明细与发票成对锁定（ORDER_ITEMS_FOLLOW_INVOICE），
    编辑路径只服务没有发票驱动标记的存量单，所以默认把 auto_generated_from 清空，
    模拟规则生效前录入的历史单；legacy=False 保留发票驱动标记，用于锁定用例。
    """
    product = ensure_test_product()
    _seed_stock(product)
    net = (Decimal(unit_price) * quantity).quantize(Decimal('0.01'))
    tax = (net * Decimal(tax_rate)).quantize(Decimal('0.01'))
    invoice_no = f'P1-1-{uuid.uuid4().hex[:10].upper()}'
    response = client.post('/api/invoices/quick', json={
        "certification_status": 'n_a', "is_red_invoice": False,
        'invoice_no': invoice_no, 'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': str(net + tax), 'tax_rate': tax_rate,
        'tax_amount': str(tax), 'counterparty_name': '虚构客户',
        'seller_name': '本账本', 'buyer_name': '虚构客户',
        'issue_date': '2026-06-15', 'sale_order_action': 'auto_create',
        "business_date": '2026-06-15',
        'items': [{'product_id': product, 'quantity': quantity,
                   'unit_price': unit_price, 'tax_rate': tax_rate,
                   'tax_amount': str(tax), 'amount_with_tax': str(net + tax)}],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    if legacy:
        order = db.get(SaleOrder, invoice.related_order_id)
        order.auto_generated_from = None
        db.commit()
    return invoice.related_order_id, product


def test_invoice_driven_sale_order_items_locked(client, db):
    """发票生成的销售单是票面的复印件：改行被拒，行与总额不变。"""
    order_id, product = _sale_order(client, db, legacy=False)
    before = [
        (item.product_id, item.quantity_l1, item.total_price_l1)
        for item in db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    ]

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 2, 'unit_price': '100.00'}],
    }, headers=_headers())

    assert response.status_code == 409, response.text
    assert response.json()['error']['code'] == 'ORDER_ITEMS_FOLLOW_INVOICE'
    db.expire_all()
    after = [
        (item.product_id, item.quantity_l1, item.total_price_l1)
        for item in db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    ]
    assert after == before


def test_sale_edit_without_tax_rate_keeps_original_rate(client, db):
    order_id, product = _sale_order(client, db)

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 2, 'unit_price': '100.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    db.expire_all()
    items = db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    assert len(items) == 1
    assert items[0].product_id == product
    assert items[0].quantity_l1 == 2
    assert items[0].tax_rate_l1 == Decimal('0.13')
    assert items[0].total_price_l1 == Decimal('200.00')


def test_sale_edit_quantity_keeps_unit_price_and_recalculates_gross(client, db):
    """改数量不改价：单价保持 100，含税总额按 12×100×1.13 重算为 1356。"""
    order_id, product = _sale_order(client, db, quantity=10, unit_price='100.00', tax_rate='0.13')

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'unit_price': '100.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    db.expire_all()
    order = db.get(SaleOrder, order_id)
    item = db.query(SaleItem).filter(SaleItem.order_id == order_id).one()
    assert item.unit_price_l1 == Decimal('100')
    assert item.total_price_l1 == Decimal('1200.00')
    assert order.tax_amount_l1 == Decimal('156.00')
    assert order.total_price_l1 == Decimal('1356.00')


def test_sale_edit_custom_total_locks_then_clearing_recovers_auto(client, db):
    """口径 A：锁定值 = 含税总额；分摊改写单价，清空锁定后按新单价重算。"""
    order_id, product = _sale_order(client, db, quantity=10, unit_price='100.00', tax_rate='0.13')

    locked = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'unit_price': '100.00'}],
        'total_price': '1130.00',
    }, headers=_headers())
    assert locked.status_code == 200, locked.text
    db.expire_all()
    order = db.get(SaleOrder, order_id)
    item = db.query(SaleItem).filter(SaleItem.order_id == order_id).one()
    assert item.unit_price_l1 == Decimal('83.333333')
    assert item.total_price_l1 == Decimal('1000.00')
    assert order.tax_amount_l1 == Decimal('130.00')
    assert order.total_price_l1 == Decimal('1130.00')
    assert item.total_price_l1 == (item.unit_price_l1 * item.quantity_l1).quantize(Decimal('0.01'))

    cleared = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'unit_price': '100.00'}],
    }, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    db.expire_all()
    order = db.get(SaleOrder, order_id)
    item = db.query(SaleItem).filter(SaleItem.order_id == order_id).one()
    assert item.unit_price_l1 == Decimal('100')
    assert order.total_price_l1 == Decimal('1356.00')
    assert order.tax_amount_l1 == Decimal('156.00')


def _service_product(client, name):
    response = client.post('/api/products', json={
        'min_stock': 0, 'initial_stock': 0,
        'name': name, 'sku': f'{name}-{uuid.uuid4().hex[:8].upper()}',
        'unit': '次', 'purchase_price': 0, 'sale_price': '100.00',
        'track_inventory': False, 'category': '服务',
    }, headers=_headers())
    assert response.status_code in (200, 201), response.text
    return response.json().get('id') or response.json().get('data', {}).get('id')


def test_sale_edit_mixed_rates_gross_total_identity(client, db):
    """多行不同税率 + 总额除不尽：末行吸差后恒等式仍精确成立。"""
    tag = uuid.uuid4().hex[:6]
    p1 = _service_product(client, f'P274-A-{tag}')
    p2 = _service_product(client, f'P274-B-{tag}')
    net1, tax1 = Decimal('300.00'), Decimal('39.00')
    net2, tax2 = Decimal('400.00'), Decimal('24.00')
    invoice_no = f'P274-{uuid.uuid4().hex[:10].upper()}'
    response = client.post('/api/invoices/quick', json={
        'certification_status': 'n_a', 'is_red_invoice': False,
        'invoice_no': invoice_no, 'direction': 'out', 'invoice_type': 'ordinary',
        'amount_with_tax': str(net1 + tax1 + net2 + tax2), 'tax_rate': '0.13',
        'tax_amount': str(tax1 + tax2), 'counterparty_name': '虚构客户',
        'seller_name': '本账本', 'buyer_name': '虚构客户',
        'issue_date': '2026-06-15', 'sale_order_action': 'auto_create',
        "business_date": '2026-06-15',
        'items': [
            {'product_id': p1, 'quantity': 2, 'unit_price': '150.00', 'tax_rate': '0.13',
             'tax_amount': str(tax1), 'amount_with_tax': str(net1 + tax1)},
            {'product_id': p2, 'quantity': 4, 'unit_price': '100.00', 'tax_rate': '0.06',
             'tax_amount': str(tax2), 'amount_with_tax': str(net2 + tax2)},
        ],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    order_id = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one().related_order_id
    # 存量单（无发票驱动标记）：发票驱动的销售单行明细与票面成对锁定，编辑路径只服务历史单
    order = db.get(SaleOrder, order_id)
    order.auto_generated_from = None
    db.commit()

    locked = client.put(f'/api/sales/{order_id}', json={
        'items': [
            {'product_id': p1, 'quantity': 2, 'unit_price': '150.00'},
            {'product_id': p2, 'quantity': 4, 'unit_price': '100.00'},
        ],
        'total_price': '1000.00',
    }, headers=_headers())
    assert locked.status_code == 200, locked.text

    db.expire_all()
    order = db.get(SaleOrder, order_id)
    items = db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    rows = {i.product_id: i for i in items}
    assert rows[p1].total_price_l1 == Decimal('393.18')
    assert rows[p2].total_price_l1 == Decimal('524.25')
    assert rows[p1].unit_price_l1 == Decimal('196.59')
    assert rows[p2].unit_price_l1 == Decimal('131.0625')

    line_taxes = [
        (i.total_price_l1 * i.tax_rate_l1).quantize(Decimal('0.01')) for i in items
    ]
    net_sum = sum(i.total_price_l1 for i in items)
    for i in items:
        assert i.total_price_l1 == (i.unit_price_l1 * i.quantity_l1).quantize(Decimal('0.01'))
    assert net_sum + sum(line_taxes) == Decimal('1000.00')
    assert order.tax_amount_l1 == sum(line_taxes)
    assert order.total_price_l1 == Decimal('1000.00')
