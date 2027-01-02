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
    """无票改行拒绝锁定总额，保留未改动的含税合计和税额。"""
    order_id, product = _sale_order(client, db, quantity=10, price="113.00", rate="0.13")

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'gross_unit_price': '113.00'}],
        'total_price': '1130.00',
    }, headers=_headers())
    assert response.status_code == 422, response.text

    order, items = _assert_total_identity(db, order_id)
    assert len(items) == 1
    assert items[0].unit_price_l1 == Decimal('100')
    assert items[0].total_price_l1 == Decimal('1000.00')
    assert order.tax_amount_l1 == Decimal('130.00')
    assert order.total_price_l1 == Decimal('1130.00')


def test_unlocked_quantity_edit_identity_through_http(client, db):
    """未锁定 10→12：单价不动，净额 1200、税额 156、总额 1356。"""
    order_id, product = _sale_order(client, db, quantity=10, price="113.00", rate="0.13")

    response = client.put(f'/api/sales/{order_id}', json={
        'items': [{'product_id': product, 'quantity': 12, 'gross_unit_price': '113.00'}],
    }, headers=_headers())
    assert response.status_code == 200, response.text

    order, items = _assert_total_identity(db, order_id)
    assert items[0].unit_price_l1 == Decimal('100')
    assert items[0].total_price_l1 == Decimal('1200.00')
    assert order.tax_amount_l1 == Decimal('156.00')
    assert order.total_price_l1 == Decimal('1356.00')


def test_create_with_custom_gross_total_identity(client, db):
    """真实蓝票票面锁总额；矛盾行先拒写，合法12件仍精确分摊1130。"""
    from uuid import uuid4
    from factories import api_create_customer
    from helpers import get_entity_id
    from models import Invoice, Inventory
    from tests.integration.test_sale_order_edit_keeps_tax_rate_p1 import _seed_stock
    from tests.integration.test_ledger_identity import _physical_snapshot

    # 一般纳税人合成账、真实采购入库和客户。禁止用维护窗口裸建无来源销售单。
    product = _seed_stock(client, quantity=100, unit_price="50.00")
    customer_id, _ = api_create_customer(client, _headers(), name="合成恒等式客户")
    invoice_no = f"P274-{uuid4().hex[:10].upper()}"
    payload = {
        "invoice_no": invoice_no, "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": "1130.00", "tax_rate": "0.13", "tax_amount": "130.00",
        "partner_id": customer_id, "counterparty_name": "合成恒等式客户",
        "seller_name": "不变量测试账本", "buyer_name": "合成恒等式客户",
        "issue_date": "2026-06-15", "business_date": "2026-06-15",
        "certification_status": "n_a", "is_red_invoice": False, "sale_order_action": "auto_create",
        "items": [{"product_id": product, "quantity": 12, "unit_price": "83.333333",
                   "tax_rate": "0.13", "tax_amount": "130.00", "amount_with_tax": "1130.00"}],
    }
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))
    contradictory = {**payload, "items": [{**payload["items"][0], "unit_price": "100.00"}]}
    refused = client.post("/api/invoices/quick", json=contradictory, headers=_headers())
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "INVOICE_AMOUNTS_NOT_BALANCED", refused.text
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before

    created = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert created.status_code == 200, created.text
    db.expire_all()
    invoice = db.query(Invoice).filter_by(account_id=1, id=get_entity_id(created.json())).one()
    assert invoice.invoice_no == invoice_no
    order, items = _assert_total_identity(db, invoice.related_order_id)
    assert order.source_invoice_id == invoice.id and order.has_invoice_l1 is True
    assert created.json()["data"]["related_order_id"] == order.id
    assert order.payment_status == "unpaid" and order.customer_id == customer_id
    assert len(items) == len(invoice.items) == 1
    assert invoice.items[0].product_id == items[0].product_id == product
    assert invoice.items[0].quantity_l1 == items[0].quantity_l1 == 12
    assert invoice.items[0].unit_price_l1 == items[0].unit_price_l1 == Decimal('83.333333')
    assert invoice.items[0].total_price_l1 == items[0].total_price_l1 == Decimal('1000.00')
    assert invoice.tax_amount_l1 == order.tax_amount_l1 == Decimal('130.00')
    assert invoice.amount_with_tax_l1 == order.total_price_l1 == Decimal('1130.00')
    assert db.query(Inventory).filter_by(account_id=1, product_id=product).one().quantity_l4 == 88
