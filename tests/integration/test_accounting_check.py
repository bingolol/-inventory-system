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


class TestCheckIncomeTaxHistoricalProfile:
    """G-36：所得税检查端点按所属期取身份，附加税减半取自营账配置（BR-25）。"""

    @staticmethod
    def _account_with_identity_change(db, account_id: int, surcharge_halved: bool):
        """当前是一般纳税人，2024 年时还是小规模；减半标记由账本配置给定。"""
        from models import Account, TaxpayerTypeHistory

        db.add(Account(
            id=account_id, name=f"跨期身份测试 {account_id}", code=f"g36-{account_id}",
            type="company", taxpayer_type_l3="general",
            surcharge_halved_l3=surcharge_halved,
        ))
        db.flush()
        db.add(TaxpayerTypeHistory(
            account_id=account_id, taxpayer_type_l3="small_scale", effective_period="2024-01",
            effective_date=date(2024, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1)))
        db.add(TaxpayerTypeHistory(
            account_id=account_id, taxpayer_type_l3="general", effective_period="2026-01",
            effective_date=date(2026, 1, 1), basis="测试身份变更",
            confirmation_status="confirmed", confirmed_at=datetime(2026, 1, 1)))
        db.commit()
        return {**HEADERS, "X-Account-ID": str(account_id)}

    def test_income_tax_uses_period_identity(self, client, db):
        """同一账本：2024 按小规模→小型微利，2026 按一般→法定 25%。"""
        headers = self._account_with_identity_change(db, 101, False)

        before = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2024-06-30", headers=headers)
        after = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2026-06-30", headers=headers)

        assert before.status_code == 200
        assert before.json()["result"]["tax_payable"] == 25000.0
        assert "小型微利企业减免" in before.json()["result"]["reduction_item"]
        assert after.status_code == 200
        assert after.json()["result"]["tax_payable"] == 125000.0

    def test_income_tax_rejects_unresolvable_identity(self, client, db):
        """无身份记录时不得回退当前 L3 字段猜测，按既有错误通道报错。"""
        from models import Account

        db.add(Account(id=102, name="无身份记录测试", code="g36-none",
                       type="company", taxpayer_type_l3="general"))
        db.commit()

        resp = client.get(
            "/api/accounting/income-tax?profit=500000&ref_date=2026-06-30",
            headers={**HEADERS, "X-Account-ID": "102"})

        assert resp.status_code == 409
        error = resp.json()["error"]
        assert error["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
        assert error["data"]["reason"] == "no_record"

    def test_income_tax_surcharge_halved_from_account_config(self, client, db):
        """属期内身份是小规模，但账本配置未减半 → 取配置值 False。"""
        headers = self._account_with_identity_change(db, 103, False)

        resp = client.get(
            "/api/accounting/income-tax?profit=200000&ref_date=2024-06-30", headers=headers)

        assert resp.status_code == 200
        assert resp.json()["result"]["surcharge_halved_l3"] is False

    def test_income_tax_surcharge_halved_true_from_account_config(self, client, db):
        """账本配置为减半 → True（同一身份，与上一例只差配置）。"""
        headers = self._account_with_identity_change(db, 104, True)

        resp = client.get(
            "/api/accounting/income-tax?profit=200000&ref_date=2026-06-30", headers=headers)

        assert resp.status_code == 200
        assert resp.json()["result"]["surcharge_halved_l3"] is True

    def test_vat_surcharge_halved_from_account_config(self, client, db):
        """显式传小规模也不推导减半；减半只认账本配置。"""
        headers = self._account_with_identity_change(db, 105, False)

        resp = client.get(
            "/api/accounting/vat?total_revenue_l1=100000&taxpayer_type=small_scale"
            "&ref_date=2026-06-30", headers=headers)

        assert resp.status_code == 200
        assert resp.json()["result"]["surcharge_halved_l3"] is False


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
