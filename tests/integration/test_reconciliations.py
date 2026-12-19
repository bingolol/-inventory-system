"""集成测试：对账管理 (routers/reconciliations.py)"""
import pytest
from decimal import Decimal
from helpers import get_account_id, get_entity_id, make_headers
from factories import api_create_customer, api_create_supplier, api_create_product, api_create_sale

HEADERS = make_headers()
H = make_headers(operator="user", account_id=get_account_id())
DATE_RANGE = "start_date=2026-01-01&end_date=2026-12-31"


class TestAllReconciliations:
    def test_all_supplier_reconciliation(self, client):
        api_create_supplier(client, HEADERS)
        resp = client.get(f"/api/reconciliations?party_type=supplier&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["party_type"] == "supplier"
        assert "summary" in data
        assert "items" in data

    def test_all_customer_reconciliation(self, client):
        api_create_customer(client, HEADERS)
        resp = client.get(f"/api/reconciliations?party_type=customer&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["party_type"] == "customer"

    def test_invalid_dates(self, client):
        resp = client.get("/api/reconciliations?party_type=supplier&start_date=abc&end_date=def", headers=HEADERS)
        assert resp.status_code in (400, 422)

    def test_invalid_party_type(self, client):
        resp = client.get(f"/api/reconciliations?party_type=invalid&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code == 422


class TestReconciliationDetail:
    @pytest.mark.parametrize("party_type", ["supplier", "customer"],
                             ids=["供应商", "客户"])
    def test_detail_not_found(self, client, party_type):
        """往来方不存在时拒绝：两类往来方同一道闸，只换 party_type。"""
        resp = client.get(
            f"/api/reconciliations/detail?party_type={party_type}"
            f"&partner_id=99999&{DATE_RANGE}", headers=HEADERS)
        # 钉 404：三码任选时 400/422 也算过，分不出「找不到」与「参数错」
        assert resp.status_code == 404, resp.text

    def test_supplier_detail_found(self, client):
        sid, _ = api_create_supplier(client, HEADERS)
        resp = client.get(f"/api/reconciliations/detail?party_type=supplier&partner_id={sid}&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["party_type"] == "supplier"
        assert "items" in data
        assert "opening_balance" in data
        # 新建往来无发生额（#122）
        assert data["opening_balance"] == 0

    def test_customer_detail_found(self, client):
        cid, _ = api_create_customer(client, HEADERS)
        resp = client.get(f"/api/reconciliations/detail?party_type=customer&partner_id={cid}&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["party_type"] == "customer"
        # 新建往来无发生额（#122）
        assert data["opening_balance"] == 0

    def test_detail_invalid_dates(self, client):
        resp = client.get("/api/reconciliations/detail?party_type=supplier&partner_id=1&start_date=abc&end_date=def", headers=HEADERS)
        assert resp.status_code in (400, 422)


class TestSupplierPartialPaymentReconciliation:
    def test_partial_payment_uses_cumulative_paid_and_remaining(self, client):
        sid, _ = api_create_supplier(client, H, name="虚构对账供应商")
        pid, _ = api_create_product(client, H, name="虚构对账商品")
        bank = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "虚构对账银行", "account_number": "REC-PARTIAL",
        }, headers=H)
        assert bank.status_code == 200, bank.text
        bank_id = get_entity_id(bank.json())
        assert client.post("/api/opening-balances", json={
            "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
            "date": "2026-01-01", "bank_balance": "1000.00", "paid_in_capital": "1000.00",
        }, headers=H).status_code == 200

        invoice = client.post("/api/invoices/quick", json={

            "certification_status": 'n_a',
            "is_red_invoice": False,
            "invoice_no": "FICT-REC-PARTIAL", "direction": "in", "invoice_type": "ordinary",
            "amount_with_tax": "100.00", "tax_amount": "0.00", "tax_rate": "0",
            "counterparty_name": "虚构对账供应商", "seller_name": "虚构对账供应商",
            "buyer_name": "虚构公司", "issue_date": "2026-06-15",
            "business_date": "2026-06-15", "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": pid, "quantity": 1,
                       "unit_price": "100.00", "tax_rate": "0"}],
        }, headers=H)
        assert invoice.status_code == 200, invoice.text
        order_id = invoice.json()["data"]["related_order_id"]

        first = client.post("/api/payments", json={
            "withholding_tax_amount": 0,
            "payment_type": "purchase", "related_entity_type": "purchase_order",
            "related_entity_id": order_id, "amount": "60.00",
            "payment_method": "company", "payment_date": "2026-06-20",
            "bank_account_id": bank_id,
        }, headers=H)
        assert first.status_code == 200, first.text

        summary = client.get(
            f"/api/reconciliations?party_type=supplier&{DATE_RANGE}", headers=HEADERS).json()
        item = next(row for row in summary["items"] if row["partner_id"] == sid)
        assert Decimal(str(item["paid_amount"])) == Decimal("60.00")
        assert Decimal(str(item["closing_balance"])) == Decimal("40.00")
        assert item["unpaid_orders"] == 1

        detail = client.get(
            f"/api/reconciliations/detail?party_type=supplier&partner_id={sid}&{DATE_RANGE}",
            headers=HEADERS).json()
        assert Decimal(str(detail["paid_amount"])) == Decimal("60.00")
        assert Decimal(str(detail["closing_balance"])) == Decimal("40.00")
        assert next(row for row in detail["items"]
                    if row["payment_status"] == "partial")["payment_status"] == "partial"

        second = client.post("/api/payments", json={
            "withholding_tax_amount": 0,
            "payment_type": "purchase", "related_entity_type": "purchase_order",
            "related_entity_id": order_id, "amount": "40.00",
            "payment_method": "company", "payment_date": "2026-06-21",
            "bank_account_id": bank_id,
        }, headers=H)
        assert second.status_code == 200, second.text
        summary = client.get(
            f"/api/reconciliations?party_type=supplier&{DATE_RANGE}", headers=HEADERS).json()
        item = next(row for row in summary["items"] if row["partner_id"] == sid)
        assert Decimal(str(item["paid_amount"])) == Decimal("100.00")
        assert Decimal(str(item["closing_balance"])) == Decimal("0.00")
        assert item["unpaid_orders"] == 0


class TestCustomerPartialReceiptReconciliation:
    """#179 客户分支累计法：部分收款的单按累计净收款算已收，剩余进期末余额。

    改前（crud/reconciliations.py 按状态算）：已收记 0.00、待收记整单 2,345.67；
    改后（复用 services.receivable_status.received_amount）：已收 1,000.00、待收 1,345.67。
    """

    RECEIVABLE = Decimal("2345.67")
    FIRST_PART = Decimal("1000.00")
    SECOND_PART = RECEIVABLE - FIRST_PART
    PERIOD = "start_date=2026-08-01&end_date=2026-08-31"

    def _open_receivable(self, client, tag):
        """开一张 2,345.67 的销售单（零税率，价税合计=应收），返回 (order_id, customer_id, name)。"""
        name = f"虚构累计对账客户{tag}"
        product_id, _ = api_create_product(client, H, name=f"虚构累计对账服务{tag}",
                                           track_inventory=False)
        customer_id, _ = api_create_customer(client, H, name=name)
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=1, unit_price=self.RECEIVABLE, tax_rate=Decimal("0"),
            business_date="2026-08-10", counterparty_name=name, buyer_name=name,
        )
        return order_id, customer_id, name

    def _receipt(self, client, order_id, amount, day):
        # 公司到账必须落到本账本已核实的银行账户，不能按首户或同额推断。
        bank = client.post("/api/bank-accounts", json={
            "balance": 0, "bank_name": "虚构累计对账银行",
            "account_number": f"REC-CUM-{day}",
        }, headers=H)
        assert bank.status_code == 200, bank.text
        bank_id = get_entity_id(bank.json())
        resp = client.post("/api/receipts", json={
            "sale_order_id": order_id, "amount": str(amount),
            "receipt_date": f"2026-08-{day}T10:00:00", "receipt_method": "company",
            "bank_account_id": bank_id,
            "description": "虚构累计对账收款",
        }, headers=H)
        assert resp.status_code == 200, resp.text

    def _summary_item(self, client, customer_id):
        summary = client.get(f"/api/reconciliations?party_type=customer&{self.PERIOD}",
                             headers=H).json()
        return next(row for row in summary["items"] if row["partner_id"] == customer_id)

    def test_partial_receipt_uses_cumulative_received(self, client):
        order_id, customer_id, _name = self._open_receivable(client, "A")
        self._receipt(client, order_id, self.FIRST_PART, "12")

        item = self._summary_item(client, customer_id)
        assert Decimal(str(item["current_amount"])) == self.RECEIVABLE
        assert Decimal(str(item["paid_amount"])) == Decimal("1000.00")
        assert Decimal(str(item["closing_balance"])) == Decimal("1345.67")
        assert item["unpaid_orders"] == 1

        detail = client.get(
            f"/api/reconciliations/detail?party_type=customer&partner_id={customer_id}&{self.PERIOD}",
            headers=H).json()
        assert Decimal(str(detail["paid_amount"])) == Decimal("1000.00")
        assert Decimal(str(detail["closing_balance"])) == Decimal("1345.67")
        row = next(r for r in detail["items"] if "销售单" in r["description"])
        assert row["payment_status"] == "partial"

    def test_second_receipt_closes_the_receivable(self, client):
        order_id, customer_id, _name = self._open_receivable(client, "B")
        self._receipt(client, order_id, self.FIRST_PART, "12")
        self._receipt(client, order_id, self.SECOND_PART, "18")

        item = self._summary_item(client, customer_id)
        assert Decimal(str(item["paid_amount"])) == self.RECEIVABLE
        assert Decimal(str(item["closing_balance"])) == Decimal("0.00")
        assert item["unpaid_orders"] == 0

    def test_opening_balance_nets_prior_period_receipts(self, client):
        """期初余额同样按累计：上期未收尾款 = 整单 − 上期已收，不再整单虚计。"""
        order_id, customer_id, _name = self._open_receivable(client, "C")
        self._receipt(client, order_id, self.FIRST_PART, "05")

        resp = client.get("/api/reconciliations/detail?party_type=customer"
                          f"&partner_id={customer_id}&start_date=2026-09-01&end_date=2026-09-30",
                          headers=H)
        assert resp.status_code == 200, resp.text
        assert Decimal(str(resp.json()["opening_balance"])) == Decimal("1345.67")
