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


def _sale_order(client, db, *, quantity=3, unit_price='100.00', tax_rate='0.13'):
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
        'items': [{'product_id': product, 'quantity': quantity,
                   'unit_price': unit_price, 'tax_rate': tax_rate,
                   'tax_amount': str(tax), 'amount_with_tax': str(net + tax)}],
    }, headers=_headers())
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()
    return invoice.related_order_id, product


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
    """显式自定义金额锁定总额；清空后再改数量恢复自动计算。"""
    order_id, product = _sale_order(client, db, quantity=10, unit_price='100.00', tax_rate='0.13')

    locked = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 10, 'unit_price': '100.00'}],
        'total_price': '1130.00',
    }, headers=_headers())
    assert locked.status_code == 200, locked.text
    db.expire_all()
    assert db.get(SaleOrder, order_id).total_price_l1 == Decimal('1130.00')
    assert db.query(SaleItem).filter(SaleItem.order_id == order_id).one().unit_price_l1 == Decimal('113')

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
