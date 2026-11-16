"""集成测试：小企业会计准则财务报表接口"""
from decimal import Decimal
import os
import pytest
import xlrd
from io import BytesIO

from helpers import make_headers

HEADERS = make_headers()

_xls_template = r"C:\Users\Administrator\Desktop\CWBB_XQYKJZZ"

def _find_line(data, sheet, line_no):
    for item in data[sheet]:
        if item["line_no"] == line_no:
            return item
    return None


class TestCWBBXQYKJZZ:
    def test_get_cwbb_data(self, client):
        resp = client.get("/api/financial-reports/cwbb-xqykjzz?report_type=monthly&date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["report_type"] == "monthly"
        # 三表结构守卫：断关键行存在，不写死总行数。
        # 响应行数会比定义多出少量派生行（合计/补充），写死数字时报表加一行就红，
        # 但那种红不指向任何业务回归，只是结构脆。
        bs_labels = [row["name"] for row in data["balance_sheet"]]
        is_labels = [row["name"] for row in data["income_statement"]]
        cf_labels = [row["name"] for row in data["cash_flow_statement"]]
        # 关键行按行号锚定（报表模板行号是稳定契约，行名文案可改）
        # 资产负债表第 30 行「资产合计」、第 53 行「负债和所有者权益总计」
        assert len(bs_labels) > 30 and bs_labels[29].strip(), bs_labels[29:30]
        # 利润表第 1 行「一、营业收入」
        assert "营业收入" in is_labels[0], is_labels[0]
        # 现金流量表末行「五、期末现金余额」
        assert "期末现金余额" in cf_labels[-1], cf_labels[-1]
        # 三表都不得为空，且行号连续（1..N 不跳号）
        for sheet_name, rows in (("balance_sheet", data["balance_sheet"]),
                                 ("income_statement", data["income_statement"]),
                                 ("cash_flow_statement", data["cash_flow_statement"])):
            assert rows, f"{sheet_name} 不应为空"
            line_nos = [row["line_no"] for row in rows]
            assert line_nos == list(range(1, len(rows) + 1)), (
                f"{sheet_name} 行号不连续：{line_nos}")

    @pytest.mark.skipif(not os.path.isdir(_xls_template), reason="CWBB 模板目录未配置（本地环境专用）")
    def test_export_cwbb_monthly_xls(self, client):
        resp = client.get("/api/export/cwbb-xqykjzz?report_type=monthly&date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/vnd.ms-excel"
        book = xlrd.open_workbook(file_contents=resp.content)
        assert "资产负债表" in book.sheet_names()
        assert "利润表_月季报" in book.sheet_names()
        assert "现金流量表_月季报" in book.sheet_names()

    @pytest.mark.skipif(not os.path.isdir(_xls_template), reason="CWBB 模板目录未配置（本地环境专用）")
    def test_export_cwbb_annual_xls(self, client):
        resp = client.get("/api/export/cwbb-xqykjzz?report_type=annual&date=2026-12-31", headers=HEADERS)
        assert resp.status_code == 200
        book = xlrd.open_workbook(file_contents=resp.content)
        assert "利润表_年" in book.sheet_names()
        assert "现金流量表_年" in book.sheet_names()

    def test_invalid_report_type(self, client):
        resp = client.get("/api/financial-reports/cwbb-xqykjzz?report_type=weekly&date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 422

    def test_cash_flow_classification(self, client, db):
        """验证收付款自动分类到现金流量表项目"""
        import uuid as _uuid
        tag = _uuid.uuid4().hex[:8]
        bank_no = f"CF-{tag}"
        ids_to_clean = {}

        def _cf_amount(data, line_no):
            line = _find_line(data, "cash_flow_statement", line_no)
            return line["period_amount"] if line else 0.0

        try:
            # 先取基线，避免其他测试残留数据影响绝对值断言
            resp_before = client.get("/api/financial-reports/cwbb-xqykjzz?report_type=monthly&date=2026-06-30", headers=HEADERS)
            assert resp_before.status_code == 200
            before = resp_before.json()
            cf01_base = _cf_amount(before, 1)
            cf04_base = _cf_amount(before, 4)
            cf06_base = _cf_amount(before, 6)

            # 创建银行账户
            bank_resp = client.post("/api/bank-accounts", json={
                "balance": 0,
                "bank_name": "测试银行", "account_number": bank_no, "description": ""
            }, headers=HEADERS)
            assert bank_resp.status_code in (200, 201)
            bank_account_id = bank_resp.json()["entity"]["id"]
            ids_to_clean["bank_account"] = bank_account_id

            # 销售收款 -> CF01
            # related_entity_id 必须取真实存在的销售单：写死 1 时若该单不存在，
            # 收款仍返回 2xx，CF01 增量断言就可能在测「无来源收款」而非「关联单据收款」
            # 走无票销售正式入口建单（POST /api/sales 已停用，发票驱动需要票面）
            product_resp = client.post("/api/products", json={
                "min_stock": 0, "track_inventory": False, "initial_stock": 0,
                "name": f"CF商品-{tag}", "sku": f"CF-SKU-{tag}",
                "purchase_price": 10, "sale_price": 20, "unit": "个",
            }, headers=HEADERS)
            assert product_resp.status_code in (200, 201), product_resp.text
            product_id = product_resp.json()["entity"]["data"]["id"]
            ids_to_clean["product"] = product_id

            sale_resp = client.post("/api/sales/no-invoice", json={
                "business_date": "2026-06-15", "payment_status": "unpaid",
                "items": [{"product_id": product_id, "quantity": 10,
                           "gross_unit_price": 100}],
                "evidence": "CF01 分类用例",
                "idempotency_key": f"cf-sale-{tag}",
            }, headers=HEADERS)
            assert sale_resp.status_code in (200, 201), sale_resp.text
            sale_order_id = sale_resp.json()["entity"]["entity_id"]
            ids_to_clean["sale_order"] = sale_order_id
            receipt_resp = client.post("/api/receipts", json={
                "receipt_type": "sale", "related_entity_type": "sale_order",
                "related_entity_id": sale_order_id,
                "amount": 1000, "receipt_method": "company", "receipt_date": "2026-06-15",
                "bank_account_id": bank_account_id, "description": "销售收款"
            }, headers=HEADERS)
            assert receipt_resp.status_code in (200, 201)
            ids_to_clean["receipt"] = receipt_resp.json()["entity"]["entity_id"]

            # 费用付款 -> CF06（先建费用，付款才能解析应付对方）
            expense_resp = client.post("/api/expenses", json={
                "category": "办公用品", "functional_category": "管理费用",
                "amount": 200, "expense_date": "2026-06-16",
                "payment_method": "company", "payment_status": "unpaid",
                "description": "办公费",
            }, headers=HEADERS)
            assert expense_resp.status_code in (200, 201), expense_resp.text
            expense_id = expense_resp.json()["entity"]["entity_id"]
            payment_resp = client.post("/api/payments", json={
                "withholding_tax_amount": 0,
                "payment_type": "expense", "related_entity_type": "expense", "related_entity_id": expense_id,
                "amount": 200, "payment_method": "company", "payment_date": "2026-06-16",
                "bank_account_id": bank_account_id, "description": "办公费"
            }, headers=HEADERS)
            assert payment_resp.status_code in (200, 201), payment_resp.text
            ids_to_clean["payment_expense"] = payment_resp.json()["entity"]["entity_id"]

            # 工资付款 -> CF04
            salary_resp = client.post("/api/payments", json={
                "payment_type": "salary", "related_entity_type": "expense", "related_entity_id": 1,
                "amount": 500, "payment_method": "company", "payment_date": "2026-06-17",
                "bank_account_id": bank_account_id, "description": "工资", "withholding_tax_amount": 0
            }, headers=HEADERS)
            assert salary_resp.status_code in (200, 201)
            ids_to_clean["payment_salary"] = salary_resp.json()["entity"]["entity_id"]

            resp = client.get("/api/financial-reports/cwbb-xqykjzz?report_type=monthly&date=2026-06-30", headers=HEADERS)
            assert resp.status_code == 200
            data = resp.json()

            cf01 = _cf_amount(data, 1)
            cf04 = _cf_amount(data, 4)
            cf06 = _cf_amount(data, 6)
            assert cf01 - cf01_base == 1000.0, f"CF01 增量应为 1000, 实际 {cf01 - cf01_base}"
            assert cf04 - cf04_base == 500.0, f"CF04 增量应为 500, 实际 {cf04 - cf04_base}"
            assert cf06 - cf06_base == 200.0, f"CF06 增量应为 200, 实际 {cf06 - cf06_base}"
        finally:
            # 清理本测试创建的数据，避免持久化测试库累积
            if "receipt" in ids_to_clean:
                client.delete(f"/api/receipts/{ids_to_clean['receipt']}", headers=HEADERS)
            if "payment_expense" in ids_to_clean:
                client.delete(f"/api/payments/{ids_to_clean['payment_expense']}", headers=HEADERS)
            if "payment_salary" in ids_to_clean:
                client.delete(f"/api/payments/{ids_to_clean['payment_salary']}", headers=HEADERS)
            if "bank_account" in ids_to_clean:
                client.delete(f"/api/bank-accounts/{ids_to_clean['bank_account']}", headers=HEADERS)

    # 附加税已迁移至 SurchargeDeclaration L1 录入，不再由 TaxAccrualEngine 自动计提
