"""集成测试：GET /api/sales 支持 customer_name / payment_status 过滤

业务场景：资金流水收款时按客户筛选未结清销售单（收款找单）。
此前前端只能拉最近 200 条前端过滤，超出即漏单；过滤必须下沉到后端。
"""
import uuid
from decimal import Decimal


from enums import PENDING_RECEIPT_PAYMENT_STATUSES
from helpers import make_headers, extract_data, uniq
from factories import (
    api_create_bank_account, api_create_product, api_create_customer, api_create_sale,
)

HEADERS = make_headers()


def _create_purchase_for_stock(client, product_id, qty=10, unit_price="10", tax_rate="0.13"):
    """发票驱动采购入库，为销售备货。unit_price 为不含税单价。返回采购单ID。"""
    from decimal import Decimal

    awt = (Decimal(qty) * Decimal(unit_price) * (1 + Decimal(tax_rate))).quantize(Decimal("0.01"))
    atw = (Decimal(qty) * Decimal(unit_price)).quantize(Decimal("0.01"))
    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"INV-IN-STOCK-{uuid.uuid4().hex[:10]}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": str(awt), "tax_rate": tax_rate, "tax_amount": str(awt - atw),
        "counterparty_name": f"备货供应商-{uuid.uuid4().hex[:6]}",
        "seller_name": "备货供应商", "buyer_name": "本公司",
        "issue_date": "2026-07-01",
        "business_date": "2026-07-01",
        "items": [{"product_id": product_id, "quantity": qty, "unit_price": unit_price, "tax_rate": tax_rate}],
        "purchase_order_action": "auto_create",
        "payment_method": "company",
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

    bank_id, _ = api_create_bank_account(client, HEADERS)
    resp = client.post("/api/receipts", json={
        "receipt_method": 'company',
        "sale_order_id": order_a,
        "amount": "113.00",
        "receipt_date": "2026-08-01T10:00:00",
        "bank_account_id": bank_id,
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


class TestPendingReceiptSubsetFilter:
    """#179 续收：「待收」是未收款 + 部分收款的业务子集，取值只能来自 enums 真相源。

    缺陷本体：列表按状态精确匹配，前端带客户名筛 unpaid 时部分收款的单查不出来，
    这张单从收款参考清单消失，用户没法继续收第二笔。
    """

    RECEIVABLE = Decimal("2345.67")
    FIRST_PART = Decimal("1000.00")

    def _sale(self, client, *, name, gross):
        """开票驱动建一张零税率销售单（价税合计=应收），返回 (order_id, customer_id, name)。"""
        product_id, _ = api_create_product(client, HEADERS, name=f"待收服务-{uniq('PR')}",
                                           track_inventory=False)
        customer_id, _ = api_create_customer(client, HEADERS, name=name)
        order_id, _ = api_create_sale(
            client, HEADERS, product_id, customer_id, qty=1, unit_price=gross, tax_rate=Decimal("0"),
            business_date="2026-09-10", counterparty_name=name, buyer_name=name,
        )
        return order_id, customer_id

    def _receipt(self, client, order_id, amount):
        bank_id, _ = api_create_bank_account(client, HEADERS)
        resp = client.post("/api/receipts", json={
            "sale_order_id": order_id, "amount": str(amount),
            "receipt_date": "2026-09-15T10:00:00", "receipt_method": "company",
            "bank_account_id": bank_id,
            "description": "待收子集回归收款",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text

    def _ids(self, client, params):
        resp = client.get("/api/sales", params={"page": 1, "page_size": 500, **params},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        return {row["id"] for row in resp.json()["items"]}

    def test_pending_receipt_subset_values_exposed_via_api_enums(self, client):
        """子集经 /api/enums 下发：前端不抄 ['unpaid','partial'] 字面量（G-33）。"""
        resp = client.get("/api/enums", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        values = resp.json()["values"]["pending_receipt_payment_status"]
        assert values == list(PENDING_RECEIPT_PAYMENT_STATUSES)
        assert values == ["unpaid", "partial"]

    def test_partial_order_found_by_subset_and_keeps_single_value_behaviour(self, client):
        name = f"待收子集客户-{uniq('PR')}"
        partial_order, _ = self._sale(client, name=name, gross=self.RECEIVABLE)
        self._receipt(client, partial_order, self.FIRST_PART)
        paid_name = f"待收子集结清客户-{uniq('PR')}"
        paid_order, _ = self._sale(client, name=paid_name, gross=self.RECEIVABLE)
        self._receipt(client, paid_order, self.RECEIVABLE)

        # 状态确实是 partial（否则本用例只是钉住 unpaid 的假绿）
        assert self._ids(client, {"payment_status": "partial"}) >= {partial_order}

        subset = ",".join(str(item) for item in PENDING_RECEIPT_PAYMENT_STATUSES)
        ids = self._ids(client, {"payment_status": subset})
        assert partial_order in ids, "部分收款的单必须仍在待收集合里，用户才能续收"
        assert paid_order not in ids, "已结清的单不应混进待收清单"

        # 单值行为不变：paid 精确匹配仍然只回已结清的这张单
        assert self._ids(client, {"payment_status": "paid"}) >= {paid_order}
        assert partial_order not in self._ids(client, {"payment_status": "paid"})

    def test_subset_filter_by_customer_name_finds_partial_order(self, client):
        """收款找单口径：客户名 + 待收子集（前端就是这两个条件一起传）。"""
        name = f"待收找单客户-{uniq('PR')}"
        partial_order, _ = self._sale(client, name=name, gross=self.RECEIVABLE)
        self._receipt(client, partial_order, self.FIRST_PART)
        paid_order, _ = self._sale(client, name=name, gross=self.RECEIVABLE)
        self._receipt(client, paid_order, self.RECEIVABLE)

        subset = ",".join(str(item) for item in PENDING_RECEIPT_PAYMENT_STATUSES)
        ids = self._ids(client, {"customer_name": name, "status": "completed",
                                 "payment_status": subset})
        assert ids == {partial_order}

    def test_subset_total_price_agrees_with_filtered_items(self, client):
        """合计与列表同口径（#180）：待收子集的 summary 只含未收 + 部分收款。"""
        name = f"待收合计客户-{uniq('PR')}"
        partial_order, _ = self._sale(client, name=name, gross=self.RECEIVABLE)
        self._receipt(client, partial_order, self.FIRST_PART)
        paid_order, _ = self._sale(client, name=name, gross=self.RECEIVABLE)
        self._receipt(client, paid_order, self.RECEIVABLE)

        subset = ",".join(str(item) for item in PENDING_RECEIPT_PAYMENT_STATUSES)
        resp = client.get("/api/sales", params={
            "page": 1, "page_size": 500, "customer_name": name, "payment_status": subset,
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert {row["id"] for row in data["items"]} == {partial_order}
        assert Decimal(str(data["summary"]["total_price"])) == self.RECEIVABLE
