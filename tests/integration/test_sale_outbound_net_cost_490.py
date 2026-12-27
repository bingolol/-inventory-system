"""#490 销售出库成本核对：按生效流水净影响核对，改数量不重复累计原出库成本。

复验报告规范轴 2：
- 2 件改 3 件，原成本 100 已冲回、实际结转 150，核对只累加正向出库报 250；
- 口径：按来源区分更正冲销、正常退货和重记，核对应有成本与生效流水净影响。
"""
import uuid
from decimal import Decimal

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import StockMove

H = make_headers(operator="user", account_id=get_account_id())


def _dup_stock_move(db, orig):
    """模拟旧缺陷留下的重复出库流水（同源同商品多记一条）。"""
    dup = StockMove(
        account_id=orig.account_id, product_id=orig.product_id,
        quantity_l1=orig.quantity_l1, unit_cost_l2=orig.unit_cost_l2,
        total_cost_l2=orig.total_cost_l2, source_type=orig.source_type,
        source_id=orig.source_id, move_date_l1=orig.move_date_l1,
        cause_source_type=orig.cause_source_type,
        cause_source_id=orig.cause_source_id,
    )
    db.add(dup)
    db.flush()
    return dup


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _seed_stock(client, quantity=200, unit_price="50.00"):
    supplier_id, _ = api_create_supplier(client, H)
    product_id, _ = api_create_product(client, H)
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
        "idempotency_key": f"seed-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=H)
    assert response.status_code == 200, response.text
    return product_id


def _create_sale(client, qty):
    product_id = _seed_stock(client)
    customer_id, _ = api_create_customer(client, H)
    created = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": qty, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=H)
    assert created.status_code == 200, created.text
    return created.json()["data"]["sale_id"], product_id, customer_id


def _add_historical_correction(db, order_id, product_id, quantity):
    """在旧账中，同一张单的旧出库及其冲回成对存在，净影响为零。"""
    effective = db.query(StockMove).filter_by(source_type="sale_order",
                                               source_id=order_id, product_id=product_id).first()
    for kind, qty in (("sale_order", -quantity), ("sale_order_reversal", quantity)):
        db.add(StockMove(account_id=effective.account_id, product_id=product_id,
                         quantity_l1=qty, unit_cost_l2=effective.unit_cost_l2,
                         total_cost_l2=effective.unit_cost_l2 * quantity,
                         source_type=kind, source_id=order_id, move_date_l1=effective.move_date_l1))
    db.commit()


def _reconcile(client):
    resp = client.get("/api/accounting/independent-reconciliation", headers=H)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body.get("data", body)


def _outbound_items(data):
    return [row for row in data["items"] if row["category"] == "outbound_cost"]


class TestSaleOutboundNetCost:
    def test_改数量后按生效流水净影响核对通过(self, client, db):
        order_id, product_id, _customer = _create_sale(client, qty=3)
        clean = _reconcile(client)
        assert _outbound_items(clean) == []
        assert clean["status"] == "passed", clean["summary"]

        _add_historical_correction(db, order_id, product_id, 2)
        one_correction = _reconcile(client)
        assert _outbound_items(one_correction) == [], _outbound_items(one_correction)
        assert one_correction["status"] == "passed", one_correction["summary"]

        _add_historical_correction(db, order_id, product_id, 1)
        two_corrections = _reconcile(client)
        assert _outbound_items(two_corrections) == [], _outbound_items(two_corrections)
        assert two_corrections["status"] == "passed", two_corrections["summary"]

    def test_改数量后再退货组合核对仍通过(self, client, db):
        order_id, product_id, _customer = _create_sale(client, qty=3)
        _add_historical_correction(db, order_id, product_id, 2)
        returned = client.post(f"/api/sales/{order_id}/return", headers=H, json={
            "return_date": "2026-06-20", "reason": "虚构退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        })
        assert returned.status_code == 200, returned.text
        data = _reconcile(client)
        assert _outbound_items(data) == [], _outbound_items(data)

    def test_真实重复入账仍被检出(self, client, db):
        order_id, product_id, _customer = _create_sale(client, qty=3)
        _add_historical_correction(db, order_id, product_id, 2)
        orig = db.query(StockMove).filter(
            StockMove.source_type == "sale_order",
            StockMove.source_id == order_id,
            StockMove.product_id == product_id,
        ).order_by(StockMove.id).first()
        assert orig is not None
        _dup_stock_move(db, orig)
        db.commit()
        data = _reconcile(client)
        outbound = _outbound_items(data)
        assert len(outbound) == 1, outbound
        assert Decimal(outbound[0]["expected_value"]) == Decimal("150.00")
        assert Decimal(outbound[0]["actual_value"]) == Decimal("300.00")
        assert Decimal(outbound[0]["difference_amount"]) == Decimal("150.00")
        assert data["status"] == "differences_found"
