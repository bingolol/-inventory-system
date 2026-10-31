"""集成测试：对账管理 (routers/reconciliations.py)"""
import pytest
from decimal import Decimal
from database import SessionLocal
from helpers import get_account_id, get_entity_id, make_headers
from factories import api_create_customer, api_create_supplier, api_create_product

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
    def test_supplier_detail_not_found(self, client):
        resp = client.get(f"/api/reconciliations/detail?party_type=supplier&partner_id=99999&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code in (400, 404, 422)

    def test_customer_detail_not_found(self, client):
        resp = client.get(f"/api/reconciliations/detail?party_type=customer&partner_id=99999&{DATE_RANGE}", headers=HEADERS)
        assert resp.status_code in (400, 404, 422)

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
            "bank_name": "虚构对账银行", "account_number": "REC-PARTIAL",
        }, headers=H)
        assert bank.status_code == 200, bank.text
        bank_id = get_entity_id(bank.json())
        assert client.post("/api/opening-balances", json={
            "date": "2026-01-01", "bank_balance": "1000.00", "paid_in_capital": "1000.00",
        }, headers=H).status_code == 200

        invoice = client.post("/api/invoices/quick", json={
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
