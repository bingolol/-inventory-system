"""销售单编辑的税率、含税单价和发票关联。"""
import uuid
from datetime import datetime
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
            gain_account_code='6601', operator="user"), session)
        session.commit()
    finally:
        session.close()
        set_maintenance_mode(False)


def _sale_order(client, db, *, quantity=3, price="101.00", rate=None):
    """从未入账的销售草稿走真实明细保存接口，覆盖含税金额与税率沿用。"""
    from helpers import get_account_id

    product = ensure_test_product()
    _seed_stock(product)
    draft = SaleOrder(account_id=get_account_id(), order_no="DRAFT-RATE", status="pending",
                      order_type="retail", has_invoice_l1=False, source_type="no_invoice",
                      payment_status="unpaid", sale_date_l1=datetime(2026, 6, 15))
    db.add(draft)
    db.commit()
    response = client.put(f'/api/sales/{draft.id}', json={
        "items": [{"product_id": product, "quantity": quantity, "gross_unit_price": price,
                   "tax_rate": rate}],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "pending"
    return draft.id, product


def test_sale_edit_without_tax_rate_keeps_original_rate(client, db):
    order_id, product = _sale_order(client, db)

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 2, 'gross_unit_price': '101.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    db.expire_all()
    items = db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    assert len(items) == 1
    assert items[0].product_id == product
    assert items[0].quantity_l1 == 2
    assert items[0].tax_rate_l1 == Decimal('0.01')
    assert items[0].total_price_l1 == Decimal('200.00')


def test_sale_edit_quantity_keeps_unit_price_and_recalculates_gross(client, db):
    """改数量不改价：单价保持 100，含税总额按 12×101 重算为 1212。"""
    order_id, product = _sale_order(client, db, quantity=10)

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'gross_unit_price': '101.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    db.expire_all()
    order = db.get(SaleOrder, order_id)
    item = db.query(SaleItem).filter(SaleItem.order_id == order_id).one()
    assert item.unit_price_l1 == Decimal('100')
    assert item.total_price_l1 == Decimal('1200.00')
    assert order.tax_amount_l1 == Decimal('12.00')
    assert order.total_price_l1 == Decimal('1212.00')


def test_sale_edit_rejects_custom_total_then_allows_auto(client, db):
    """锁定总额被拒绝，原价不变。"""
    order_id, product = _sale_order(client, db, quantity=10)

    locked = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'gross_unit_price': '101.00'}],
        'total_price': '1130.00',
    }, headers=_headers())
    assert locked.status_code == 422 and "锁定总额" in locked.text
    db.expire_all()
    order = db.get(SaleOrder, order_id)
    assert order.total_price_l1 == Decimal('1010.00')
    assert order.items[0].gross_unit_price_l1 == Decimal('101.00')

    cleared = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'gross_unit_price': '101.00'}],
    }, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    db.expire_all()
    order = db.get(SaleOrder, order_id)
    item = db.query(SaleItem).filter(SaleItem.order_id == order_id).one()
    assert item.unit_price_l1 == Decimal('100')
    assert order.total_price_l1 == Decimal('1212.00')
    assert order.tax_amount_l1 == Decimal('12.00')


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

    locked = client.put(f'/api/sales/{order_id}', json={
        'items': [
            {'product_id': p1, 'quantity': 2, 'unit_price': '150.00'},
            {'product_id': p2, 'quantity': 4, 'unit_price': '100.00'},
        ],
        'total_price': '1000.00',
    }, headers=_headers())
    assert locked.status_code == 409, locked.text
    assert locked.json()["error"]["code"] == "ORDER_ITEMS_FOLLOW_INVOICE"
    db.expire_all()
    assert db.get(SaleOrder, order_id).total_price_l1 == Decimal("763.00")

    # 多税率锁总额只在内部建单路径使用，独立验证分摊与尾差。
    from datetime import datetime
    from commands.orders._lifecycle import OrderLifecycle
    from helpers import get_account_id
    from schemas.order import SaleItemCreate
    order = OrderLifecycle.create_sale_order(
        db=db, account_id=get_account_id(), operator="user",
        items=[SaleItemCreate(product_id=pid, quantity=q, unit_price=u, tax_rate=r).to_orm_kwargs()
               for pid, q, u, r in [(p1, 2, 150, "0.13"), (p2, 4, 100, "0.06")]],
        sale_date=datetime(2026, 6, 15), has_invoice=True,
        total_price=Decimal("1000.00"), auto_generated_from="TEST-MIXED")
    items = order.items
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
