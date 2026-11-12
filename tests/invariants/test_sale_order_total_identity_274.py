"""#274 销售单总额恒等式（quick 层不变量）

口径 A：锁定值 = 含税总额，分摊到行时改写单价。任何保存路径都必须满足：
  1. Σ item.total_price_l1 + Σ 行税额 == order.total_price_l1
  2. item.total_price_l1 == round(item.unit_price_l1 × item.quantity_l1, 2)
  3. order.tax_amount_l1 == Σ round(item.total_price_l1 × item.tax_rate_l1, 2)

这里走真实 HTTP 保存路径（PUT /api/sales/{id}），不再只测辅助函数。
"""
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from models import SaleItem, SaleOrder
from tests.integration.test_sale_order_edit_keeps_tax_rate_p1 import _headers, _sale_order

Q2 = Decimal('0.01')


@pytest.fixture
def client(db, bootstrap_db, monkeypatch):
    """复用不变量层的临时库，把 HTTP 侧会话绑到同一个库。"""
    from main import app
    import database
    from database import get_db
    from test_support.auth import test_auth_headers
    from test_support.http_client import IsolatedTestClient

    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.get_bind()))
    app.dependency_overrides[get_db] = lambda: db
    test_auth_headers(account_id=1, db=db)
    with IsolatedTestClient(
            app, token_provider=lambda: test_auth_headers(account_id=1, db=db)) as c:
        c.headers.update({"X-Operator": "user", "X-Account-ID": "1"})
        yield c
    app.dependency_overrides.clear()


def _assert_total_identity(db, order_id):
    db.expire_all()
    order = db.get(SaleOrder, order_id)
    items = db.query(SaleItem).filter(SaleItem.order_id == order_id).all()
    assert items, "销售单明细不能为空"

    net_sum = sum(i.total_price_l1 for i in items)
    line_taxes = [(i.total_price_l1 * i.tax_rate_l1).quantize(Q2) for i in items]
    for item in items:
        assert item.total_price_l1 == (item.unit_price_l1 * item.quantity_l1).quantize(Q2), \
            f"行小计与单价×数量不一致: item={item.id}"
    assert net_sum + sum(line_taxes) == order.total_price_l1, \
        f"净额+行税额 != 订单总额: {net_sum} + {sum(line_taxes)} != {order.total_price_l1}"
    assert order.tax_amount_l1 == sum(line_taxes), "订单税额必须等于行税额之和"
    return order, items


def test_locked_gross_total_identity_through_http(client, db):
    """锁定 1130（13% 单行）：净额 1000、单价 83.333333、税额 130、总额 1130。"""
    order_id, product = _sale_order(client, db, quantity=10, unit_price='100.00', tax_rate='0.13')

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'unit_price': '100.00'}],
        'total_price': '1130.00',
    }, headers=_headers())
    assert response.status_code == 200, response.text

    order, items = _assert_total_identity(db, order_id)
    assert len(items) == 1
    assert items[0].unit_price_l1 == Decimal('83.333333')
    assert items[0].total_price_l1 == Decimal('1000.00')
    assert order.tax_amount_l1 == Decimal('130.00')
    assert order.total_price_l1 == Decimal('1130.00')


def test_unlocked_quantity_edit_identity_through_http(client, db):
    """未锁定 10→12：单价不动，净额 1200、税额 156、总额 1356。"""
    order_id, product = _sale_order(client, db, quantity=10, unit_price='100.00', tax_rate='0.13')

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'unit_price': '100.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    order, items = _assert_total_identity(db, order_id)
    assert items[0].unit_price_l1 == Decimal('100')
    assert items[0].total_price_l1 == Decimal('1200.00')
    assert order.tax_amount_l1 == Decimal('156.00')
    assert order.total_price_l1 == Decimal('1356.00')


def test_create_with_custom_gross_total_identity(db, bootstrap_db, monkeypatch):
    """新建带自定义总额（下单命令真实路径）：同一恒等式成立。"""
    from datetime import datetime
    from sqlalchemy.orm import sessionmaker
    import database
    from commands.orders._lifecycle import OrderLifecycle
    from database import set_maintenance_mode
    from factories import ensure_test_product
    from schemas.order import SaleItemCreate
    from tests.integration.test_sale_order_edit_keeps_tax_rate_p1 import _seed_stock

    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.get_bind()))
    set_maintenance_mode(True)
    try:
        product = ensure_test_product()
    finally:
        set_maintenance_mode(False)
    _seed_stock(product)

    set_maintenance_mode(True)
    try:
        order = OrderLifecycle.create_sale_order(
            db=db, account_id=1, operator='test',
            items=[SaleItemCreate(
                product_id=product, quantity=12, unit_price=Decimal('100.00'),
                tax_rate=Decimal('0.13')).to_orm_kwargs()],
            sale_date=datetime(2026, 6, 15),
            has_invoice=True,
            total_price=Decimal('1130.00'),
            auto_generated_from='TEST-INV-274',
            deduct_inventory=True,
        )
        db.commit()
    finally:
        set_maintenance_mode(False)

    order, items = _assert_total_identity(db, order.id)
    assert items[0].unit_price_l1 == Decimal('83.333333')
    assert items[0].total_price_l1 == Decimal('1000.00')
    assert order.tax_amount_l1 == Decimal('130.00')
    assert order.total_price_l1 == Decimal('1130.00')
