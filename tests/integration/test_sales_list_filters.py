"""集成测试：GET /api/sales 支持 customer_name / payment_status 过滤

业务场景：资金流水收款时按客户筛选未结清销售单（收款找单）。
此前前端只能拉最近 200 条前端过滤，超出即漏单；过滤必须下沉到后端。
"""
import uuid

import pytest

from helpers import make_headers, extract_data
from factories import api_create_product, api_create_customer, api_create_sale

HEADERS = make_headers()


def _create_purchase_for_stock(client, product_id, qty=10, unit_price="10", tax_rate="0.13"):
    """发票驱动采购入库，为销售备货。unit_price 为不含税单价。返回采购单ID。"""
    from decimal import Decimal

    awt = (Decimal(qty) * Decimal(unit_price) * (1 + Decimal(tax_rate))).quantize(Decimal("0.01"))
    atw = (Decimal(qty) * Decimal(unit_price)).quantize(Decimal("0.01"))
    resp = client.post("/api/invoices/quick", json={
        "invoice_no": f"INV-IN-STOCK-{uuid.uuid4().hex[:10]}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": str(awt), "tax_rate": tax_rate, "tax_amount": str(awt - atw),
        "counterparty_name": f"备货供应商-{uuid.uuid4().hex[:6]}",
        "seller_name": "备货供应商", "buyer_name": "本公司",
        "issue_date": "2026-07-01",
        "items": [{"product_id": product_id, "quantity": qty, "unit_price": unit_price, "tax_rate": tax_rate}],
        "purchase_order_action": "auto_create",
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"备货采购失败: {resp.text}"


def _create_two_customers_one_paid(client):
    """建两个客户各一张销售单；客户A 全额收款 → paid，客户B 保持 unpaid。

    返回 (name_a, name_b, order_a_id, order_b_id)
    """
    from decimal import Decimal

    product_id, _ = api_create_product(client, HEADERS)
    _create_purchase_for_stock(client, product_id)
    _, cust_a_json = api_create_customer(client, HEADERS)
    _, cust_b_json = api_create_customer(client, HEADERS)
    name_a = extract_data(cust_a_json)["name"]
    name_b = extract_data(cust_b_json)["name"]

    # unit_price 为不含税单价；A: 100×1×1.13=113.00  B: 50×2×1.13=113.00
    order_a, _ = api_create_sale(
        client, HEADERS, product_id, customer_id=None,
        qty=1, unit_price=Decimal("100"), tax_rate=Decimal("0.13"),
        counterparty_name=name_a, buyer_name=name_a,
    )
    assert order_a is not None, "销售单A未生成"
    order_b, _ = api_create_sale(
        client, HEADERS, product_id, customer_id=None,
        qty=2, unit_price=Decimal("50"), tax_rate=Decimal("0.13"),
        counterparty_name=name_b, buyer_name=name_b,
    )
    assert order_b is not None, "销售单B未生成"

    resp = client.post("/api/receipts", json={
        "sale_order_id": order_a,
        "amount": "113.00",
        "receipt_date": "2026-08-01T10:00:00",
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"收款失败: {resp.text}"
    return name_a, name_b, order_a, order_b


class TestSalesListFilters:
    def test_filter_by_customer_name(self, client):
        name_a, name_b, order_a, _ = _create_two_customers_one_paid(client)

        resp = client.get("/api/sales", params={"customer_name": name_a}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert items, "按客户过滤后应至少有一条销售单"
        assert all(i["customer_name"] == name_a for i in items)
        assert {i["id"] for i in items} == {order_a}

    def test_filter_by_payment_status_unpaid(self, client):
        name_a, name_b, order_a, order_b = _create_two_customers_one_paid(client)

        resp = client.get("/api/sales", params={"payment_status": "unpaid"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        ids = {i["id"] for i in resp.json()["items"]}
        assert order_b in ids, "未收款的B单应在 unpaid 结果中"
        assert order_a not in ids, "已全额收款的A单不应出现在 unpaid 结果中"

    def test_filter_combined_customer_and_unpaid(self, client):
        name_a, name_b, order_a, order_b = _create_two_customers_one_paid(client)

        resp = client.get(
            "/api/sales",
            params={"customer_name": name_a, "payment_status": "unpaid"},
            headers=HEADERS,
        )
        assert resp.status_code == 200, resp.text
        assert {i["id"] for i in resp.json()["items"]} == set(), "已收款客户的 unpaid 结果应为空"

        resp = client.get(
            "/api/sales",
            params={"customer_name": name_b, "payment_status": "unpaid"},
            headers=HEADERS,
        )
        assert {i["id"] for i in resp.json()["items"]} == {order_b}

    def test_filter_nonexistent_customer_returns_empty(self, client):
        _create_two_customers_one_paid(client)

        resp = client.get(
            "/api/sales", params={"customer_name": "绝不存在的客户XYZ"}, headers=HEADERS
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["items"] == []
