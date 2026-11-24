"""经营报表 API 的数量与金额契约（#201 补强）。

职责：`/api/reports/overview` 与 `/api/reports/trend` 的 **API 层权威测试**。
前端只调这两个读接口（frontend/src/api/finance.js）；订单明细的对外出口
是 `/api/export/purchases|sales`（空对手方形态钉在 test_export.py）与
orders 列表接口——`/api/reports/purchase|sale` 两个零调用方透传端点已删（#354）。

这里钉住的真实契约：
1. overview 的当日采购/销售笔数与金额按 COMPLETED + date.today() 精确聚合；
   商品总数与库存净额口径同验；
2. trend 返回长度 == days 的数组，每格 {date, purchase_amount, sale_amount}，
   末格是今天，今日金额只落末格；
3. 种子金额口径唯一：0 税率单据使「不含税金额 == 价税合计」，避免净额/含税歧义；
4. 单据对手方来自「开票时 counterparty_name 命中已存在的 Supplier/Customer」
   的名称匹配（commands/orders/_invoice.py）——本文件显式播种对手方，
   不用 factories.api_create_sale（它把 counterparty_name 写死成"测试客户"）。
"""
from decimal import Decimal

from datetime import date

import pytest

from factories import (
    _extract_related_order_id, api_create_customer, api_create_product,
    api_create_supplier,
)
from helpers import make_headers, uniq

HEADERS = make_headers("user")

SUPPLIER_NAME = "报表演示供应商"
CUSTOMER_NAME = "报表演示客户"


def _post_order_invoice(client, *, direction, counterparty, qty, unit_price, issue_date,
                        product_id, action_key):
    """发票驱动建一张已完成单据（0 税率 ⇒ 金额口径唯一）。返回 (order_id, 金额)。

    action_key: 采购传 purchase_order_action，销售传 sale_order_action。
    counterparty 需是已播种的 Supplier/Customer 名，否则单据不挂对手方，
    报表对应名称列为 None。
    """
    amount = (Decimal(qty) * Decimal(unit_price)).quantize(Decimal("0.01"))
    is_purchase = direction == "in"
    payload = {

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"REP-{'IN' if is_purchase else 'OUT'}-{uniq('ORD')}",
        "direction": direction, "invoice_type": "ordinary",
        "amount_with_tax": str(amount), "tax_rate": "0", "tax_amount": "0.00",
        "counterparty_name": counterparty,
        "seller_name": counterparty if is_purchase else "本账本",
        "buyer_name": "本账本" if is_purchase else counterparty,
        "issue_date": issue_date, "business_date": issue_date, action_key: "auto_create",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price), "tax_rate": "0"}],
    }
    if is_purchase:
        payload["payment_method"] = "company"
    resp = client.post("/api/invoices/quick", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), f"发票驱动建单失败: {resp.text}"
    return _extract_related_order_id(resp.json()), amount


def _create_purchase(client, *, qty=10, unit_price="100.00", issue_date="2026-06-15"):
    product_id, _ = api_create_product(client, HEADERS, name=f"报表演示品-{uniq('BRP')}")
    return _post_order_invoice(
        client, direction="in", counterparty=SUPPLIER_NAME, qty=qty,
        unit_price=unit_price, issue_date=issue_date, product_id=product_id,
        action_key="purchase_order_action")


def _create_sale(client, *, qty=4, unit_price="250.00", issue_date="2026-06-20"):
    product_id, _ = api_create_product(client, HEADERS, name=f"报表演示售-{uniq('BRS')}",
                                       track_inventory=False)
    return _post_order_invoice(
        client, direction="out", counterparty=CUSTOMER_NAME, qty=qty,
        unit_price=unit_price, issue_date=issue_date, product_id=product_id,
        action_key="sale_order_action")


class TestReportOverview:
    """/api/reports/overview —— 看板首屏聚合。

    此前全仓对该端点的唯一访问是半年业务模拟里 `assert == 200`，从不核对
    任何数字（#201 探针：overview 零真实访问）。它由 crud.get_reports 按
    date.today() 过滤当日单据，故本类用「今天」日期的采购/销售喂数。
    """

    @pytest.fixture(scope="class")
    def seed(self, client):
        """今日一张采购、今日一张销售；金额口径唯一（0 税率）。"""
        today = date.today().strftime("%Y-%m-%d")
        api_create_supplier(client, HEADERS, name=SUPPLIER_NAME)
        api_create_customer(client, HEADERS, name=CUSTOMER_NAME)
        _pid, purchase_amount = _create_purchase(
            client, qty=5, unit_price="100.00", issue_date=today)
        _sid, sale_amount = _create_sale(
            client, qty=2, unit_price="50.00", issue_date=today)
        return {"purchase_amount": purchase_amount, "sale_amount": sale_amount,
                "today": today}

    def test_today_counts_and_amounts(self, client, seed):
        """当日采购/销售笔数与金额按 COMPLETED + date.today() 精确聚合。"""
        body = client.get("/api/reports/overview", headers=HEADERS).json()

        assert body["today_purchase_count"] == 1
        assert Decimal(str(body["today_purchase_amount"])) == seed["purchase_amount"]
        assert body["today_sale_count"] == 1
        assert Decimal(str(body["today_sale_amount"])) == seed["sale_amount"]

    def test_product_and_stock_totals(self, client, seed):
        """商品总数与库存净额：本类恰建 2 个商品，采购入库 qty=5。"""
        body = client.get("/api/reports/overview", headers=HEADERS).json()

        assert body["total_products"] == 2
        # 采购商品 track=True 入库 5；销售商品由 _create_sale 建（track=False），不占库存
        assert body["positive_stock_count"] == 5
        assert body["negative_stock_count"] == 0
        assert body["total_inventory_quantity"] == 5


class TestReportTrend:
    """/api/reports/trend —— 近 N 日采购/销售走势。

    同样此前零真实访问。契约：返回长度 == days 的数组，每格
    {date, purchase_amount, sale_amount}，末格是今天（crud.get_trend）。
    """

    @pytest.fixture(scope="class")
    def seed(self, client):
        today = date.today().strftime("%Y-%m-%d")
        api_create_supplier(client, HEADERS, name=SUPPLIER_NAME)
        api_create_customer(client, HEADERS, name=CUSTOMER_NAME)
        _pid, purchase_amount = _create_purchase(
            client, qty=5, unit_price="100.00", issue_date=today)
        _sid, sale_amount = _create_sale(
            client, qty=2, unit_price="50.00", issue_date=today)
        return {"purchase_amount": purchase_amount, "sale_amount": sale_amount,
                "today": today}

    def test_window_length_and_shape(self, client, seed):
        body = client.get("/api/reports/trend", params={"days": 7},
                          headers=HEADERS).json()

        assert len(body) == 7
        assert set(body[0]) == {"date", "purchase_amount", "sale_amount"}
        # 末格是今天
        assert body[-1]["date"] == seed["today"]

    def test_today_amounts_land_in_last_bucket(self, client, seed):
        """今日单据金额落在末格，其余格为 0（窗口内无其它单据）。"""
        body = client.get("/api/reports/trend", params={"days": 7},
                          headers=HEADERS).json()

        assert Decimal(str(body[-1]["purchase_amount"])) == seed["purchase_amount"]
        assert Decimal(str(body[-1]["sale_amount"])) == seed["sale_amount"]
        window_purchase = sum(Decimal(str(b["purchase_amount"])) for b in body)
        assert window_purchase == seed["purchase_amount"], "趋势合计与末格不一致"
