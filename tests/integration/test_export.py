"""集成测试：导出功能 (routers/export.py)"""
import csv
import io
import pytest
from decimal import Decimal
from io import BytesIO
from openpyxl import load_workbook
from database import SessionLocal
from helpers import get_account_id, uniq
from factories import api_create_product, api_create_customer, api_create_supplier

from helpers import make_headers
from tests.integration.test_order_reports_api import _post_order_invoice, HEADERS as ORDER_HEADERS

HEADERS = make_headers()

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _count_excel_rows(content):
    wb = load_workbook(BytesIO(content))
    ws = wb.active
    return ws.max_row


def _is_csv(content):
    text = content.decode("utf-8-sig")
    return "," in text


class TestExportCsvShape:
    """各导出端点的 CSV 形态：200 + 可解析出逗号分隔内容（excel/筛选变体留在各主题类）。"""

    @pytest.mark.parametrize(
        "path",
        [
            "/api/export/inventory?format=csv",
            "/api/export/purchases?format=csv",
            "/api/export/sales?format=csv",
            "/api/export/profit?format=csv",
        ],
        ids=["inventory", "purchases", "sales", "profit"],
    )
    def test_export_csv_shape(self, client, path):
        resp = client.get(path, headers=HEADERS)
        assert resp.status_code == 200
        assert _is_csv(resp.content)


class TestExportProducts:
    def test_export_products_excel(self, client):
        api_create_product(client, HEADERS)
        resp = client.get("/api/export/products?format=excel", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert _count_excel_rows(resp.content) >= 2

    def test_export_products_csv(self, client):
        api_create_product(client, HEADERS)
        resp = client.get("/api/export/products?format=csv", headers=HEADERS)
        assert resp.status_code == 200
        assert "text/csv" in resp.headers["content-type"]
        assert _is_csv(resp.content)


class TestExportInventory:
    @pytest.mark.parametrize("query, label", [
        pytest.param("format=excel", "默认全量", id="default"),
        pytest.param("format=excel&alert_only=true", "只看告警", id="alert_only"),
    ])
    def test_export_inventory_excel(self, client, query, label):
        """库存导出两种口径都要出真 xlsx（至少表头行）。"""
        resp = client.get(f"/api/export/inventory?{query}", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert _count_excel_rows(resp.content) >= 1, label


class TestExportPurchases:
    @pytest.mark.parametrize("query, label", [
        pytest.param("format=excel", "默认全量", id="default"),
        pytest.param("format=excel&start_date=2026-01-01&end_date=2026-12-31",
                     "日期区间", id="date_filter"),
    ])
    def test_export_purchases_excel(self, client, query, label):
        """采购导出两种口径都要出真 xlsx；日期参数被忽略也会在这里露出来。"""
        api_create_product(client, HEADERS)
        api_create_supplier(client, HEADERS)
        resp = client.get(f"/api/export/purchases?{query}", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert _count_excel_rows(resp.content) >= 1, label


class TestExportSales:
    @pytest.mark.parametrize("query, label", [
        pytest.param("format=excel", "默认全量", id="default"),
        pytest.param("format=excel&start_date=2026-01-01&end_date=2026-12-31",
                     "日期区间", id="date_filter"),
    ])
    def test_export_sales_excel(self, client, query, label):
        """销售导出两种口径都要出真 xlsx。"""
        api_create_product(client, HEADERS)
        api_create_customer(client, HEADERS)
        resp = client.get(f"/api/export/sales?{query}", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert _count_excel_rows(resp.content) >= 1, label


class TestExportProductsBatch:
    @pytest.mark.parametrize("product_ids, label", [
        pytest.param("", "空 id", id="empty"),
        pytest.param("abc", "非数字 id", id="non_numeric"),
    ])
    def test_export_batch_invalid_ids(self, client, product_ids, label):
        """products-batch 的 id 参数非法时必须拒，不能静默导出空表。"""
        resp = client.get(f"/api/export/products-batch?product_ids={product_ids}",
                          headers=HEADERS)
        # 两种非法 id 都走 schema 校验：固定 422 + VALIDATION_ERROR
        # （原来双码放行，掩盖了校验层与业务层的归属差别）
        assert resp.status_code == 422, f"{label}: {resp.text}"
        assert resp.json()['error']['code'] == 'VALIDATION_ERROR', f"{label}: {resp.text}"

    @pytest.mark.parametrize("query_suffix, check", [
        pytest.param("", "xlsx", id="default_excel"),
        pytest.param("&format=csv", "csv", id="csv"),
    ])
    def test_export_batch_formats(self, client, query_suffix, check):
        """products-batch 两种格式都出真内容：默认 xlsx，csv 时是真 CSV。"""
        pid, _ = api_create_product(client, HEADERS)
        resp = client.get(f"/api/export/products-batch?product_ids={pid}{query_suffix}",
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        if check == "csv":
            assert _is_csv(resp.content), resp.content[:100]
        else:
            assert resp.headers["content-type"] == XLSX_CONTENT_TYPE


class TestExportProfit:
    @pytest.mark.parametrize("query, label", [
        pytest.param("format=excel", "默认全量", id="default"),
        pytest.param("format=excel&start_date=2026-01-01&end_date=2026-12-31",
                     "日期区间", id="date_filter"),
    ])
    def test_export_profit_excel(self, client, query, label):
        """利润导出两种口径都要出真 xlsx。"""
        resp = client.get(f"/api/export/profit?{query}", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == XLSX_CONTENT_TYPE
        assert _count_excel_rows(resp.content) >= 1, label

    def test_export_profit_matches_filing_income_statement(self, client):
        """导出利润数字必须与申报口径利润表逐项相等，订单行只作业务计数。"""
        start, end = "2026-01-01", "2026-12-31"
        income = client.get(
            f"/api/financial-reports/income-statement?start_date={start}&end_date={end}",
            headers=HEADERS,
        )
        assert income.status_code == 200, income.text
        filing = income.json()
        resp = client.get(
            f"/api/export/profit?format=excel&start_date={start}&end_date={end}",
            headers=HEADERS,
        )
        assert resp.status_code == 200, resp.text
        wb = load_workbook(BytesIO(resp.content))
        ws = wb.active
        labels = {"营业收入", "营业成本", "净利润"}
        cells = {}
        for row in ws.iter_rows(min_row=1, max_row=12, values_only=True):
            for index, cell in enumerate(row or ()):
                if cell in labels and index + 1 < len(row):
                    cells[cell] = row[index + 1]
        assert Decimal(str(cells["营业收入"])) == Decimal(str(filing["revenue"]))
        assert Decimal(str(cells["营业成本"])) == Decimal(str(filing["cost_of_goods_sold"]))
        assert Decimal(str(cells["净利润"])) == Decimal(str(filing["net_profit"]))
        assert any(
            "业务计数" in str(cell)
            for row in ws.iter_rows(values_only=True)
            for cell in row if cell
        )


class TestExportOrderNullCounterparty:
    """导出「订单到行」的空对手方形态（#354：透传读接口删除后，导出是订单明细唯一权威出口之一）。

    采购与销售对缺失对手方的兜底刻意不同：采购给空串、销售给「散客」。
    按现状钉住——将来若把「订单到行」装配提到一处，这里逼出显式决策，不许静默换形态。

    两条腿的建单通道由行为决定：
    - 采购走发票驱动，counterparty_name 不命中供应商表时自动生单**不建**供应商，
      o.supplier 为 None → 导出空串；
    - 销售走无票销售（customer_id 可空=散客）：发票驱动销项生单会按名**新建**客户
      （commands/orders/_invoice_orders.py），o.customer 恒有值，「散客」兜底只对
      直建的无客户销售单可达。
    """

    @pytest.fixture(scope="class")
    def seed(self, client):
        pid_p, _ = api_create_product(client, ORDER_HEADERS, name=f"导出空对手方采购-{uniq('ENP')}")
        pid_s, _ = api_create_product(client, ORDER_HEADERS, name=f"导出空对手方销售-{uniq('ENS')}",
                                      track_inventory=False)
        purchase_id, _ = _post_order_invoice(
            client, direction="in", counterparty="不命中供应商表的对手方", qty=2,
            unit_price="30.00", issue_date="2026-06-15", product_id=pid_p,
            action_key="purchase_order_action")
        resp = client.post("/api/sales/no-invoice", json={
            "business_date": "2026-06-16", "payment_status": "paid",
            "items": [{"product_id": pid_s, "quantity": 1, "gross_unit_price": "60.00"}],
            "idempotency_key": f"export-null-customer-{uniq('ENC')}",
        }, headers=ORDER_HEADERS)
        assert resp.status_code == 200, resp.text
        sale_id = resp.json()["data"]["sale_id"]
        return {"purchase_id": purchase_id, "sale_id": sale_id}

    def _csv_rows(self, client, path):
        resp = client.get(path, headers=ORDER_HEADERS)
        assert resp.status_code == 200, resp.text
        text = resp.content.decode("utf-8-sig")
        return list(csv.reader(io.StringIO(text)))

    def test_purchase_export_blank_supplier(self, client, seed):
        rows = self._csv_rows(client, "/api/export/purchases?format=csv")
        assert rows[0][3] == "供应商"
        row = next(r for r in rows[1:] if r[1] == str(seed["purchase_id"]))
        assert row[3] == "", f"无供应商的采购单导出应为空串，实得：{row[3]!r}"

    def test_sale_export_falls_back_to_walk_in(self, client, seed):
        rows = self._csv_rows(client, "/api/export/sales?format=csv")
        assert rows[0][3] == "客户"
        row = next(r for r in rows[1:] if r[1] == str(seed["sale_id"]))
        assert row[3] == "散客", f"无客户的销售单导出应兜底「散客」，实得：{row[3]!r}"
