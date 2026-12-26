"""税款缴款差异汇总与年度属期对照 集成测试 — 票 #289 T3

场景：三口径并列（申报 declared_amount_for / 正式缴款 tax_paid_amount / 缴款登记行）、
差异只展示不调平；report_evidence 年度属期分支；declaration-status 年度查询；
预检与照填清单的未匹配提示接线。
"""

from datetime import date, datetime
from decimal import Decimal

import pytest

import models
import models_finance
from helpers import make_headers

HEADERS = make_headers("user")

ANNUAL_ANCHOR = "annual:2026-01-01:2026-12-31"


def _declare_annual(client, period="2026", amount="87.84"):
    # 官方字段按原表自洽传入：应补＝实际应纳−累计预缴（差异块申报侧才有基准金额）
    resp = client.post("/api/tax/income-tax-declaration?force=true", json={
        "special_business_prepaid": 0,
        "period": period,
        "actual_tax_payable": amount,
        "declared_prepaid_cumulative": 0,
        "tax_supplement": amount,
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["data"]["declaration"]


def _register(client, **overrides):
    payload = {
        "tax_type": "income_tax",
        "tax_period": "2026",
        "amount_l1": "87.76",
        "tax_office_query_date_l1": "2026-05-20",
        "personal_payment_date_l1": "2026-05-19",
        "payer_name_l1": "陈洪亮",
    }
    payload.update(overrides)
    resp = client.post("/api/tax/payment-registrations", json=payload, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["data"]


def _differences(client):
    resp = client.get("/api/tax/payment-differences", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _find(rows, tax_type, period):
    return next(row for row in rows
                if row["tax_type"] == tax_type and row["period"] == period)


def seed_bank(client, balance="200.00"):
    """公司付款要有银行余额；造数先例同 test_tax_declaration.TestAnnualIncomeTaxDeclaration."""
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
            "bank_name": "虚构测试银行", "account_number": "6222600000000289",
        }, headers=HEADERS)
    assert response.status_code == 200, response.text
    bank_id = response.json()["id"]
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False,
        "date": "2026-01-01",
        "bank_balance": balance,
        "paid_in_capital": balance,
    }, headers=HEADERS)
    if response.status_code == 409:
        # 同日期已有生效期初：未影响后续业务时要求确认替换，已影响后续业务时直接拒绝
        assert response.json()["error"]["code"] in (
            "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED",
            "OPENING_BALANCE_REBUILD_BLOCKED",
        ), response.text
        # 余额在前序用例建的账户上，回有钱的那个账户
        funded = [row for row in client.get("/api/bank-accounts", headers=HEADERS).json()["items"]
                  if row["account_number"] == "6222600000000289"]
        return max(funded, key=lambda row: Decimal(str(row["balance"])))["id"]
    assert response.status_code == 200, response.text
    return bank_id


class TestTaxPeriodRangeAnnual:
    """report_evidence 缴款属期归属：年度 YYYY 扩 1/1–12/31，畸形属期仍回落 None。

    两个入口都钉：`_tax_period_range` 是 report_evidence 的归属入口，
    `parse_period_bounds` 是它下游的解析函数（`tax_period_bounds` 内调）。
    年度分支同源，所以并成一张参数表而不是各写一条。
    """

    @pytest.mark.parametrize("call", [
        pytest.param("_tax_period_range", id="report_evidence-归属入口"),
        pytest.param("parse_period_bounds", id="period-解析入口"),
    ])
    def test_annual_period_covers_whole_year(self, call):
        if call == "_tax_period_range":
            from services.report_evidence import _tax_period_range as fn
        else:
            from utils.period import parse_period_bounds as fn
        assert fn("2025") == (date(2025, 1, 1), date(2025, 12, 31))

    def test_month_and_quarter_unchanged(self):
        from services.report_evidence import _tax_period_range
        assert _tax_period_range("2025-06") == (date(2025, 6, 1), date(2025, 6, 30))
        assert _tax_period_range("2025-Q1") == (date(2025, 1, 1), date(2025, 3, 31))

    def test_unknown_period_returns_none(self):
        from services.report_evidence import _tax_period_range
        assert _tax_period_range(None) is None
        assert _tax_period_range("2025-13") is None
        assert _tax_period_range("abc") is None
        assert _tax_period_range("202") is None


class TestPaymentDifferencesEndpoint:
    """/api/tax/payment-differences：三口径并列，差异只展示不调平。"""

    def test_annual_difference_row_87_84_vs_87_76(self, client):
        """验收样例 1：2025 年度所得税申报 87.84，登记实缴 87.76，差异 0.08 只展示。"""
        declaration = _declare_annual(client, period="2025", amount="87.84")
        registration = _register(client, tax_period="2025", amount_l1="87.76")
        payload = _differences(client)
        row = _find(payload["rows"], "income_tax", "2025")
        assert Decimal(str(row["declared_amount"])) == Decimal("87.84")
        assert Decimal(str(row["paid_amount"])) == Decimal("0.00")
        assert Decimal(str(row["registered_amount"])) == Decimal("87.76")
        assert Decimal(str(row["total_paid_amount"])) == Decimal("87.76")
        assert Decimal(str(row["difference"])) == Decimal("0.08")
        assert row["status"] == "unmatched"
        assert row["status_label"] == "申报与实缴未匹配"
        assert row["declared_source"]["snapshot_id"] == declaration["id"]
        # 申报日期缺证留空（#294：不写录入时间冒充），差异块显示「申报日期待核」
        assert declaration["declared_at"] is None
        assert row["declared_source"]["declared_date"] is None
        entry = row["registered_source"][0]
        assert entry["registration_id"] == registration["id"]
        # 双日期并存：税务查询日与个人付款日各自保留，不覆盖任何一方
        assert entry["tax_office_query_date"] == "2026-05-20"
        assert entry["personal_payment_date"] == "2026-05-19"
        assert entry["payer_name"] == "陈洪亮"
        assert any("不自动补税" in note for note in payload["notes"])

    def test_overpaid_quarter_row_6_39_vs_118_81(self, client):
        """验收样例 2：2026-Q1 申报 6.39、登记实缴 118.81，多缴 −112.42 只展示。"""
        _declare_annual(client, period="2026-Q1", amount="6.39")
        _register(client, tax_period="2026-Q1", amount_l1="118.81")
        payload = _differences(client)
        row = _find(payload["rows"], "income_tax", "2026-Q1")
        assert Decimal(str(row["declared_amount"])) == Decimal("6.39")
        assert Decimal(str(row["registered_amount"])) == Decimal("118.81")
        assert Decimal(str(row["difference"])) == Decimal("-112.42")
        assert row["status"] == "unmatched"

    def test_matched_row_with_formal_payment(self, client):
        """正式缴款等额到平：申报 100、缴款 100 → matched，登记合计 0。"""
        _declare_annual(client, period="2026-Q2", amount="100.00")
        bank_id = seed_bank(client)
        payment = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "100.00",
            "payment_date": "2026-08-15T00:00:00",
            "tax_type": "income_tax",
            "tax_period": "2026-Q2",
            "bank_account_id": bank_id,
            "description": "虚构季度等额缴款",
        }, headers=HEADERS)
        assert payment.status_code in (200, 201), payment.text
        payload = _differences(client)
        row = _find(payload["rows"], "income_tax", "2026-Q2")
        assert row["status"] == "matched"
        assert Decimal(str(row["paid_amount"])) == Decimal("100.00")
        assert Decimal(str(row["registered_amount"])) == Decimal("0.00")
        assert Decimal(str(row["difference"])) == Decimal("0.00")
        assert row["paid_source"][0]["payment_id"] > 0
        assert row["paid_source"][0]["payment_date"] == "2026-08-15"

    def test_direct_payment_underpay_posts_actual_amount(self, client):
        """#298 直接付款通道同样按实缴入账：申报 87.84、缴 87.76，差 0.08 只展示。"""
        _declare_annual(client, period="2026-Q3", amount="87.84")
        bank_id = seed_bank(client)
        payment = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "87.76",
            "payment_date": "2026-10-23T00:00:00",
            "tax_type": "income_tax",
            "tax_period": "2026-Q3",
            "bank_account_id": bank_id,
            "description": "按实缴入账（少缴 0.08 保留）",
        }, headers=HEADERS)
        assert payment.status_code in (200, 201), payment.text
        payload = _differences(client)
        row = _find(payload["rows"], "income_tax", "2026-Q3")
        assert Decimal(str(row["declared_amount"])) == Decimal("87.84")
        assert Decimal(str(row["paid_amount"])) == Decimal("87.76")
        assert Decimal(str(row["difference"])) == Decimal("0.08")
        assert row["status"] == "unmatched"

    def test_registration_without_declaration_keeps_unknown(self, client):
        """有缴款无申报快照：申报侧保持 None 不当作 0，差额未知。"""
        _register(client, tax_type="iit", tax_period="2026-06", amount_l1="50.00")
        payload = _differences(client)
        row = _find(payload["rows"], "iit", "2026-06")
        assert row["declared_amount"] is None
        assert row["difference"] is None
        assert row["status"] == "payment_without_declaration"
        assert row["status_label"] == "有缴款无申报快照"

    def test_converted_registration_not_double_counted(self, client, db):
        """登记转付款后计入正式缴款、不再计入登记合计：同一笔钱不重复。"""
        db.add(models.Payment(
            account_id=1, payment_type="tax", payment_method="company",
            amount_l1=Decimal("30.00"), withholding_tax_amount_l1=Decimal("0"),
            payment_date_l1=datetime(2026, 6, 10, 0, 0, 0),
            tax_type="vat", tax_period="2026-06"))
        db.add(models_finance.TaxPaymentRegistration(
            account_id=1, tax_type="vat", tax_period="2026-06",
            amount_l1=Decimal("30.00"), verification_status="verified",
            unverified_fields=[], status="converted"))
        db.commit()
        payload = _differences(client)
        row = _find(payload["rows"], "vat", "2026-06")
        assert Decimal(str(row["paid_amount"])) == Decimal("30.00")
        assert Decimal(str(row["registered_amount"])) == Decimal("0.00")
        assert Decimal(str(row["total_paid_amount"])) == Decimal("30.00")

    def test_counts_and_notes_shape(self, client):
        payload = _differences(client)
        counts = payload["counts"]
        assert counts["rows"] == len(payload["rows"])
        assert counts["rows"] == sum(
            counts[key] for key in ("matched", "unmatched", "declared_unpaid",
                                    "payment_without_declaration"))
        assert payload["notes"] and all(isinstance(note, str) for note in payload["notes"])


class TestDeclarationStatusAnnualPeriod:
    """declaration-status 年度属期对照：period=YYYY 不再 422。"""

    def test_annual_period_returns_income_row(self, client):
        declaration = _declare_annual(client, period="2026", amount="87.84")
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2026", "tax_type": "income_tax"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert [row["period"] for row in rows] == ["2026"]
        row = rows[0]
        assert row["status"] == "已申报未缴"
        assert Decimal(str(row["declared_amount"])) == Decimal("87.84")
        assert Decimal(str(row["paid_amount"])) == Decimal("0.00")
        assert Decimal(str(row["remaining_amount"])) == Decimal("87.84")
        assert row["snapshot_id"] == declaration["id"]
        assert row["period_start"] == "2026-01-01"
        assert row["period_end"] == "2026-12-31"

    def test_annual_period_paid_via_registration_stays_formal_view(self, client):
        """登记层缴款不进 declaration-status 的 paid（那是 tax_paid_amount 口径）；差异在
        payment-differences 里并列可见，两视图各说各的口径。"""
        _declare_annual(client, period="2027", amount="87.84")
        _register(client, tax_period="2027", amount_l1="87.76")
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2027", "tax_type": "income_tax"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        row = resp.json()[0]
        assert Decimal(str(row["paid_amount"])) == Decimal("0.00")

    def test_annual_period_without_tax_type_lists_year_periods(self, client):
        _declare_annual(client, period="2026", amount="87.84")
        resp = client.get("/api/tax/declaration-status", params={"period": "2026"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        tax_types = {row["tax_type"] for row in resp.json()}
        assert {"vat", "surcharge", "income_tax"} <= tax_types


class TestReportMismatchHints:
    """报表预检与照填清单的未匹配提示：桥差形状，只展示不推定。

    类内共享同一临时库（conftest 类级重置），各用例用不同年度属期造数互不干扰。
    """

    def test_precheck_carries_mismatch_block(self, client):
        _declare_annual(client, period="2026", amount="87.84")
        _register(client, tax_period="2026", amount_l1="87.76")
        resp = client.get("/api/report-precheck",
                          params={"anchor_key": "annual:2026-01-01:2026-12-31"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        block = resp.json()["tax_payment_mismatch"]
        assert block["has_mismatch"] is True
        keys = [column["key"] for column in block["columns"]]
        assert keys == ["declared", "paid", "registered"]
        difference = next(item for item in block["differences"]
                          if item["key"] == "income_tax:2026")
        assert difference["amount"] == "0.08"
        assert any("不自动调平" in note for note in block["notes"])
        assert any("应交税费" in note for note in block["notes"])

    def test_fill_list_carries_mismatch_block(self, client):
        _declare_annual(client, period="2027", amount="87.84")
        _register(client, tax_period="2027", amount_l1="87.76")
        resp = client.get("/api/report-fill-list",
                          params={"anchor_key": "annual:2027-01-01:2027-12-31"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        block = resp.json()["tax_payment_mismatch"]
        assert block["has_mismatch"] is True
        difference = next(item for item in block["differences"]
                          if item["key"] == "income_tax:2027")
        assert difference["amount"] == "0.08"

    def test_window_overlap_scopes_rows(self, client):
        """窗口裁剪：2026 年度报表不含 2025 年度属期的差异行。"""
        _declare_annual(client, period="2025", amount="10.00")
        _register(client, tax_period="2025", amount_l1="9.00")
        resp = client.get("/api/report-precheck",
                          params={"anchor_key": ANNUAL_ANCHOR}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        block = resp.json()["tax_payment_mismatch"]
        assert all(not item["key"].startswith("income_tax:2025")
                   for item in block["differences"])
