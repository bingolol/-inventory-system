"""集成测试：会计准则检查 (routers/accounting_check.py)"""
from datetime import date, datetime

import pytest

from helpers import make_headers

HEADERS = make_headers()


class TestCheckInvoiceAmounts:
    def test_valid_invoice_amounts(self, client):
        resp = client.get("/api/accounting/invoice-amounts?amount_with_tax=103&tax_amount=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_invalid_invoice_amounts(self, client):
        resp = client.get("/api/accounting/invoice-amounts?amount_with_tax=105.50&tax_amount=3.07", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "result" in data
        assert "amount_without_tax" in data["result"]


class TestCheckDepreciation:
    def test_depreciation_straight_line(self, client):
        resp = client.get("/api/accounting/depreciation?method=年限平均法&original_value=12000&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_depreciation_double_declining(self, client):
        resp = client.get("/api/accounting/depreciation?method=双倍余额递减法&original_value=12000&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_depreciation_sum_of_years(self, client):
        resp = client.get("/api/accounting/depreciation?method=年数总和法&original_value=12000&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_invalid_method(self, client):
        resp = client.get("/api/accounting/depreciation?method=未知法&original_value=12000&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert "不支持" in data["violations"][0]

    def test_invalid_parameters(self, client):
        resp = client.get("/api/accounting/depreciation?method=年限平均法&original_value=0&salvage_rate=0.05&useful_life=12&months_used=3", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert "原值必须大于0" in data["violations"][0]


class TestCheckAmortization:
    def test_valid_amortization(self, client):
        resp = client.get("/api/accounting/amortization?original_value=60000&useful_life=60&months_used=12", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_invalid_amortization_params(self, client):
        resp = client.get("/api/accounting/amortization?original_value=0&useful_life=60&months_used=0", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is False
        assert "原值必须大于0" in data["violations"][0]


@pytest.mark.golden
class TestCheckVat:
    def test_vat_general(self, client):
        resp = client.get("/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=general&input_tax_l1=3000&output_tax_l1=13000&ref_date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_vat_small_scale(self, client):
        resp = client.get("/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=small_scale&ref_date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["valid"] is True


class TestCheckVatHistoricalProfile:
    def test_vat_uses_period_profile(self, client, db):
        """现已转一般：按 ref_date 回溯 2024 年仍按小规模判断。"""
        from models import Account, TaxpayerTypeHistory

        account = Account(
            id=99, name="历史画像测试", code="hist-test", type="company",
            taxpayer_type_l3="general",
        )
        db.add(account)
        db.flush()
        db.add(TaxpayerTypeHistory(
            account_id=99, taxpayer_type_l3="small_scale", effective_period="2024-01",
            effective_date=date(2024, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1)))
        db.add(TaxpayerTypeHistory(
            account_id=99, taxpayer_type_l3="general", effective_period="2026-01",
            effective_date=date(2026, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1)))
        db.commit()

        headers = {**HEADERS, "X-Account-ID": "99"}
        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&ref_date=2024-06-30",
            headers=headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True
        assert data["result"]["ordinary_tax"] == 0.0
        assert data["result"]["is_at_or_above_threshold"] is False


class TestCheckIncomeTax:
    def test_income_tax_small_micro(self, client):
        resp = client.get("/api/accounting/income-tax?profit=200000&taxpayer_type=small_micro&ref_date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert data["valid"] is True

    def test_income_tax_general(self, client):
        resp = client.get("/api/accounting/income-tax?profit=500000&taxpayer_type=general&ref_date=2026-06-30", headers=HEADERS)
        assert resp.status_code == 200
        assert resp.json()["valid"] is True


class TestCheckRequiresRefDate:
    """BR-21：政策所属期由调用方显式传入，禁止按当前日期兜底。"""

    def test_vat_requires_ref_date(self, client):
        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=general&output_tax_l1=13000",
            headers=HEADERS,
        )
        assert resp.status_code == 422
        assert "ref_date" in resp.json()["error"]["data"]["fields"]

    def test_income_tax_requires_ref_date(self, client):
        resp = client.get(
            "/api/accounting/income-tax?profit=200000&taxpayer_type=small_micro",
            headers=HEADERS,
        )
        assert resp.status_code == 422
        assert "ref_date" in resp.json()["error"]["data"]["fields"]


class TestCheckBalanceSheet:
    def test_balance_sheet_valid(self, client):
        resp = client.get("/api/accounting/balance-sheet?date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "valid" in data


class TestCheckIncomeStatement:
    def test_income_statement_valid(self, client):
        resp = client.get("/api/accounting/income-statement?start_date=2026-01-01&end_date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "valid" in data


class TestCheckCashFlow:
    def test_cash_flow_valid(self, client):
        resp = client.get("/api/accounting/cash-flow?start_date=2026-01-01&end_date=2026-06-26", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "valid" in data
