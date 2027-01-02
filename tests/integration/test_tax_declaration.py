"""税务申报声明 集成测试 — TDD tracer bullet"""

import uuid
from datetime import date, datetime

import pytest
from decimal import Decimal

import models
import models_finance
from helpers import get_entity_id, make_headers
from tests.integration.test_red_invoice_lines import _business_rows
from tests.factories import api_create_customer, api_create_product
from workspace import get_test_run_id
import database

HEADERS = make_headers("user")


def _switch_identity(client, db, effective_date=date(2026, 6, 17)):
    return _change_identity(client, db, "general", effective_date)


def _change_identity(client, db, taxpayer_type, effective_date):
    response = client.put("/api/accounts/1", headers=HEADERS, json={
        "name": "合成税务身份测试账本",
        "taxpayer_type": taxpayer_type, "effective_date": effective_date.isoformat(),
        "basis": "合成主管机关身份通知书",
    })
    assert response.status_code == 200, response.text
    db.expire_all()
    fact = db.query(models.TaxpayerTypeHistory).filter_by(
        account_id=1, effective_date=effective_date, taxpayer_type_l3=taxpayer_type).one()
    assert fact.confirmation_status == "confirmed"
    assert fact.basis == "合成主管机关身份通知书"
    return db.get(models.Account, 1)


def _assert_historical_fixture(client, db):
    """Only construct explicit synthetic historical facts, never use an app Session."""
    run_id = get_test_run_id()
    assert run_id
    health = client.get("/api/health")
    assert health.status_code == 200 and health.json()["test_run_id"] == run_id
    assert not isinstance(db, database.SecureSession)
    assert db.get_bind().url == database.get_engine().url
    assert not (db.new or db.dirty or db.deleted)


def _declare_initial_income(client, period="2026-Q3", actual="0"):
    response = client.post("/api/tax/income-tax-declaration", json={
        "special_business_prepaid": 0, "period": period,
        "actual_tax_payable": actual, "declared_prepaid_cumulative": 0,
        "tax_supplement": actual,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response


def _version_rows(client, tax_type, period):
    response = client.get("/api/tax/declaration-versions", params={
        "period": period, "tax_type": tax_type,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_version_rejected(client, db, path, body, *, params=None):
    before = _business_rows(db)
    response = client.post(path, json=body, params=params, headers=HEADERS)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["data"].get("current_declaration_id") is not None
    assert _business_rows(db) == before
    return error


def _out_invoice(client, db, invoice_no, issue_date, revenue, rate, *,
                 invoice_type="ordinary", tax=None):
    actual_tax = (revenue * rate).quantize(Decimal("0.01")) if tax is None else tax
    # Direct invoice creation here is real HTTP, not a made-up invoice/GL row.
    customer_name = "合成客户-" + invoice_no
    customer_id, _ = api_create_customer(client, HEADERS, name=customer_name)
    product_id, _ = api_create_product(client, HEADERS, track_inventory=False, category="服务")
    response = client.post("/api/invoices/quick", headers=HEADERS, json={
        "invoice_no": invoice_no, "direction": "out", "invoice_type": invoice_type,
        "issue_date": issue_date.isoformat(), "business_date": issue_date.isoformat(),
        "tax_rate": str(rate), "tax_amount": str(actual_tax),
        "amount_with_tax": str(revenue + actual_tax),
        "counterparty_name": customer_name, "seller_name": "测试账本",
        "buyer_name": customer_name, "partner_id": customer_id,
        "certification_status": "n_a", "is_red_invoice": False,
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": str(revenue),
                   "tax_rate": str(rate), "tax_amount": str(actual_tax),
                   "amount_with_tax": str(revenue + actual_tax)}],
    })
    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.get(models.Invoice, response.json()["data"]["id"])
    assert invoice.amount_without_tax_l1 == revenue and invoice.tax_amount_l1 == actual_tax
    assert invoice.amount_with_tax_l1 == revenue + actual_tax
    return invoice


@pytest.fixture
def calendar_2026(monkeypatch):
    """The pending-list route is a current-year view, not a historical report."""
    from routers import tax_declaration

    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 10, 24)

    monkeypatch.setattr(tax_declaration, "date", FixedDate)


class TestNewAccountBaseline:
    """网页建账默认今天时，当期属期仍可用。"""

    def test_new_account_current_period_status_and_pending(self, client, db):
        code = f"NEW-BASELINE-{uuid.uuid4().hex[:8]}"
        created = client.post("/api/accounts", json={
            "type": 'company', "urban_tax_rate_tier": 'city',
            "name": "虚构新账本", "code": code, "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        account_id = created.json()["id"]
        headers = make_headers("user", account_id=account_id)
        today = date.today()
        period = f"{today.year}-{today.month:02d}"
        expected = f"{today.year}-Q{(today.month - 1) // 3 + 1}"

        status = client.get("/api/tax/declaration-status", params={
            "period": period, "tax_type": "vat"}, headers=headers)
        assert status.status_code == 200, status.text
        rows = status.json()
        assert [row["period"] for row in rows] == [expected]
        quarter_start_month = (today.month - 1) // 3 * 3 + 1
        assert rows[0]["period_start"] == f"{today.year}-{quarter_start_month:02d}-01"

        pending = client.get("/api/tax/pending-declarations", headers=headers)
        assert pending.status_code == 200, pending.text
        assert any(item["period"] == expected for item in pending.json())


@pytest.mark.usefixtures("fresh_tables")
class TestVATDeclaration:
    """VAT 申报声明"""

    def test_declare_vat_creates_snapshot(self, client):
        """提交 VAT 申报 → 锁定快照，返回 vat_payable_l1"""
        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"提交 VAT 申报失败: {resp.text}"
        data = resp.json()
        assert data["ok"] is True
        assert "data" in data
        assert data["data"]["period"] == "2026-Q2"
        assert isinstance(data["data"]["vat_payable_l1"], float)
        # 实测钉值（#122）：该场景 Q2 小规模无销项发票，应纳税额为 0；
        # 若种子变化使应纳税额非 0，此处应改为断言具体金额而非类型
        assert data["data"]["vat_payable_l1"] == 0.0

    def test_declare_duplicate_period_fails(self, client):
        """同一期间重复提交 VAT 申报 → 409；前置快照由本用例自建。"""
        created = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert created.status_code in (200, 201), created.text
        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        # 与所得税同一个码：VAT 本来也支持 force 覆盖，说「禁止重复申报」不成立
        assert error["code"] == "DECLARATION_OVERRIDE_CONFIRM_REQUIRED", error
        assert error["action"] == "user_confirm", error
        assert "2026-Q2" in error["message"], error

    def test_pending_declarations_returns_list(self, client):
        """查询待申报期间 → 返回列表"""
        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        assert isinstance(items, list)
        assert len(items) >= 1, "待申报列表不应为空"

    def test_list_declarations_contains_q2(self, client):
        """查询已申报列表 → 包含本用例自建的 Q2 快照。"""
        created = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert created.status_code in (200, 201), created.text
        resp = client.get("/api/tax/declarations", headers=HEADERS)
        assert resp.status_code == 200
        decls = resp.json()
        periods = [d["period"] for d in decls]
        assert "2026-Q2" in periods


@pytest.mark.usefixtures("fresh_tables")
class TestSurchargeDeclaration:
    """附加税申报声明"""

    def test_surcharge_needs_vat_declaration_first(self, client):
        """未提交 VAT 就录附加税 → 报错"""
        resp = client.post("/api/tax/surcharge-declaration", json={
            "period": "2026-Q3",
            "urban_construction_tax_l1": 15.89,
            "education_surcharge_l1": 6.81,
            "local_education_surcharge_l1": 4.54,
        }, headers=HEADERS)
        assert resp.status_code == 422, f"应报错但没有: {resp.text}"
        assert "VAT 尚未申报" in resp.text

    def test_declare_surcharge_success(self, client):
        """提交 VAT 后录入附加税 → 成功过账"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), f"提交 VAT 申报失败: {vat.text}"

        resp = client.post("/api/tax/surcharge-declaration", json={
            "period": "2026-Q2",
            "urban_construction_tax_l1": 15.89,
            "education_surcharge_l1": 6.81,
            "local_education_surcharge_l1": 4.54,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), f"录入附加税失败: {resp.text}"
        data = resp.json()
        assert data["ok"] is True
        assert data["data"]["period"] == "2026-Q2"
        assert data["data"]["total"] == pytest.approx(15.89 + 6.81 + 4.54, 0.01)
        # 本用例是首次录入（前面没有同期间附加税申报），
        # 所以 posted 必须是 new；双接受时「首次过账」与「幂等未变」分不出来
        assert data["data"]["posted"] == "new", data["data"]

    def test_pending_shows_surcharge_declared(self, client, calendar_2026):
        """录入附加税后，待办状态验证（本用例自行补齐前置声明，不依赖用例顺序）"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), f"提交 VAT 申报失败: {vat.text}"
        sur = client.post("/api/tax/surcharge-declaration", json={
            "period": "2026-Q2",
            "urban_construction_tax_l1": 15.89,
            "education_surcharge_l1": 6.81,
            "local_education_surcharge_l1": 4.54,
        }, headers=HEADERS)
        assert sur.status_code in (200, 201), f"录入附加税失败: {sur.text}"

        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        q2 = next((it for it in items if it["period"] == "2026-Q2"), None)
        assert q2 is not None, "2026-Q2 应在待办清单中"
        assert q2["surcharge_declared"] is True
        assert q2["status"] == "surcharge_declared"


@pytest.mark.usefixtures("fresh_tables")
class TestIncomeTaxDeclaration:
    """企业所得税预缴申报快照 + 缴款归属状态；每例自建真实前置。"""

    def test_declare_income_tax_creates_snapshot(self, client):
        # 官方事实显式传 0：0 是金额值不是空值，原样保存
        resp = client.post("/api/tax/income-tax-declaration", json={
            "special_business_prepaid": 0,
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
            "actual_tax_payable": 0,
            "tax_supplement": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declaration"]["period"] == "2026-Q3"
        assert data["declaration"]["fact_source"] == "official"
        assert Decimal(str(data["declaration"]["declared_prepaid_cumulative_l1"])) == Decimal("0")
        assert Decimal(str(data["declaration"]["tax_supplement_l1"])) == Decimal("0")
        assert data["official_fact_check"]["formula_verified"] is True

    def test_duplicate_income_tax_declaration_fails(self, client):
        _declare_initial_income(client)
        resp = client.post("/api/tax/income-tax-declaration", json={
            "special_business_prepaid": 0,
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "DECLARATION_OVERRIDE_CONFIRM_REQUIRED", error
        assert error["action"] == "user_confirm", error
        assert "2026-Q3" in error["message"], error

    def test_list_income_tax_declarations(self, client):
        _declare_initial_income(client)
        resp = client.get("/api/tax/income-tax-declarations", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert [row["period"] for row in resp.json()] == ["2026-Q3"]

    def test_declaration_status_derived(self, client):
        _declare_initial_income(client)
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2026-Q3", "tax_type": "income_tax",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        row = resp.json()[0]
        assert row["status"] == "已缴清"
        assert Decimal(str(row["declared_amount"])) == Decimal("0")
        assert Decimal(str(row["paid_amount"])) == Decimal("0")
        assert row["unattributed_payment_count"] == 0

        check = client.get("/api/tax/check", params={"period": "2026-09"}, headers=HEADERS)
        assert check.status_code == 200, check.text
        payload = check.json()
        assert "income_tax_summary" in payload
        assert any(item["tax_type"] == "income_tax" for item in payload["declaration_status"])

    def test_declaration_status_without_tax_type_returns_all(self, client):
        _declare_initial_income(client)
        resp = client.get("/api/tax/declaration-status", params={"period": "2026-Q3"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert {"vat", "surcharge", "income_tax"} <= {row["tax_type"] for row in rows}

    def test_force_revises_income_tax_snapshot_without_destroying_prior(self, client, db):
        old = _declare_initial_income(client).json()["data"]["declaration"]
        body = {"special_business_prepaid": 0, "period": "2026-Q3", "declared_prepaid_cumulative": 0}
        # The old force-only client may not replace an already saved official fact.
        _assert_version_rejected(client, db, "/api/tax/income-tax-declaration", body,
                                 params={"force": True})
        revision = {**body, "expected_current_id": old["id"],
                    "revision_reason": "合成申报资料订正，补退项尚未取得",
                    "source_evidence": "合成正式更正申报回执"}
        resp = client.post("/api/tax/income-tax-declaration", params={"force": True},
                           json=revision, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        current = resp.json()["data"]["declaration"]
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        assert len(listed) == 1 and listed[0]["id"] == current["id"]
        # Missing official entries remain NULL on the new version; the original 0 remains.
        assert listed[0]["tax_supplement_l1"] is None
        assert listed[0]["fact_source"] == "official"
        prior, successor = _version_rows(client, "income_tax", "2026-Q3")
        assert prior["id"] == old["id"] and Decimal(str(prior["tax_supplement_l1"])) == Decimal("0.00") and not prior["is_current"]
        assert successor["id"] == current["id"] and successor["supersedes_id"] == old["id"]
        assert successor["tax_supplement_l1"] is None and successor["is_current"]
        assert successor["source_evidence"] == revision["source_evidence"]
        before = _business_rows(db)
        replay = client.post("/api/tax/income-tax-declaration", params={"force": True},
                             json=revision, headers=HEADERS)
        assert replay.status_code == 200 and replay.json()["data"]["id"] == current["id"], replay.text
        assert replay.json()["data"]["replayed"] and _business_rows(db) == before


@pytest.mark.usefixtures("fresh_tables")
class TestAnnualIncomeTaxDeclaration:
    """所得税年度属期（汇算清缴）：快照、缴款基准精确匹配、缴款闸门（#221 A 方案）

    用例各自建立所需快照，不依赖类内顺序。
    """

    def _declare_annual(self, client, actual="100.00", period="2026"):
        # A100000 第38行＝第36行实际应纳−第37行累计预缴（分摊前口径），官方字段齐全自洽
        return client.post("/api/tax/income-tax-declaration?force=true", json={
            "special_business_prepaid": 0,
            "period": period,
            "actual_tax_payable": actual,
            "declared_prepaid_cumulative": 0,
            "tax_supplement": actual,
        }, headers=HEADERS)

    def _seed_bank(self, client, balance="200.00"):
        """公司付款要有银行余额；造数先例同 test_private_advance_tax_payment._seed_bank。"""
        response = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "虚构测试银行", "account_number": "6222600000000101",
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
            "bank_items": [{"bank_account_id": bank_id, "amount": balance}],
        }, headers=HEADERS)
        assert response.status_code == 200, response.text
        return bank_id

    def test_declare_annual_period_creates_snapshot(self, client):
        """年度属期 YYYY：period_start=1月1日、period_end=12月31日，第32行按公式。"""
        resp = self._declare_annual(client)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]["declaration"]
        assert data["period"] == "2026"
        assert data["period_start"] == "2026-01-01"
        assert data["period_end"] == "2026-12-31"
        assert Decimal(str(data["tax_supplement_l1"])) == Decimal("100.00")
        assert Decimal(str(data["actual_tax_payable_l1"])) == Decimal("100.00")

    def test_declared_amount_for_matches_period_exactly(self, client, db):
        """income_tax 缴款基准按 period 精确匹配：年度行只应答 YYYY，季度只应答本季。"""
        from crud.finance.tax_declarations import declared_amount_for

        resp = self._declare_annual(client)
        assert resp.status_code in (200, 201), resp.text
        quarterly = client.post("/api/tax/income-tax-declaration?force=true", json={
            "special_business_prepaid": 0,
            "period": "2026-Q3",
            "actual_tax_payable": "60.00",
            "declared_prepaid_cumulative": 0,
            "tax_supplement": "60.00",
        }, headers=HEADERS)
        assert quarterly.status_code in (200, 201), quarterly.text

        annual_id, annual_amount = declared_amount_for(db, 1, "income_tax", "2026")
        assert annual_id is not None
        assert Decimal(str(annual_amount)) == Decimal("100.00")

        quarter_id, quarter_amount = declared_amount_for(db, 1, "income_tax", "2026-Q3")
        assert quarter_id is not None and quarter_id != annual_id
        assert Decimal(str(quarter_amount)) == Decimal("60.00")

        # 未申报属期不串行：季度问不到年度行，反之亦然
        assert declared_amount_for(db, 1, "income_tax", "2026-Q4") == (None, None)

    def test_annual_income_tax_payment_passes_gate(self, client, db):
        """缴款闸扩为季度或年度：tax_period=YYYY 的所得税缴款可过闸并落账。"""
        resp = self._declare_annual(client, period="2025")
        assert resp.status_code in (200, 201), resp.text
        declaration_id = resp.json()["data"]["declaration"]["id"]
        bank_id = self._seed_bank(client)
        payment = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "100.00",
            "payment_date": "2026-04-15T00:00:00",
            "tax_type": "income_tax",
            "tax_period": "2025",
            "idempotency_key": "annual-income-payment-2025",
            "bank_account_id": bank_id,
            "description": "虚构年度汇算清缴缴款",
        }, headers=HEADERS)
        assert payment.status_code in (200, 201), payment.text
        record = get_entity_id(payment.json())
        assert record is not None
        assert payment.json()["data"]["tax_period"] == "2025"
        assert db.get(models.Payment, record).tax_declaration_id == declaration_id
        assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("100.00")
        status = _status(client, "2025", "income_tax").json()[0]
        assert status["status"] == "已缴清" and Decimal(str(status["remaining_amount"])) == 0

    def test_annual_duplicate_payment_blocked(self, client, db):
        """年度属期与季度同一重复闸：已缴清后再缴按 DUPLICATE_TAX_PAYMENT 拒绝。"""
        # 独立账本内自行建立上一年度已申报事实及真实银行资金。
        resp = self._declare_annual(client, period="2025")
        assert resp.status_code in (200, 201), resp.text
        bank_id = self._seed_bank(client)
        payload = {
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "100.00",
            "payment_date": "2026-04-15T00:00:00",
            "idempotency_key": "annual-income-payment-first",
            "tax_type": "income_tax",
            "tax_period": "2025",
            "bank_account_id": bank_id,
        }
        first = client.post("/api/payments", json=payload, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        # 换金额避免被付款层自动幂等键按同一内容重放接住（先例
        # test_private_advance_tax_payment.py:1009），让重复缴款闸真正触发
        before = _business_rows(db)
        duplicate = client.post("/api/payments", json={**payload, "amount": "0.01",
                                "idempotency_key": "annual-income-payment-distinct"}, headers=HEADERS)
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["error"]["code"] == "DUPLICATE_TAX_PAYMENT"
        assert _business_rows(db) == before


def _account_without_history(client, db, code=None):
    response = client.post("/api/accounts", headers=HEADERS, json={
        "name": "合成历史无身份账本", "code": code or f"no-identity-{uuid.uuid4().hex[:8]}",
        "type": "company", "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert response.status_code == 200, response.text
    aid = response.json()["id"]
    db.expire_all()
    facts = db.query(models.TaxpayerTypeHistory).filter_by(account_id=aid).all()
    assert len(facts) == 1
    db.load_history((facts[0], None))
    assert db.query(models.TaxpayerTypeHistory).filter_by(account_id=aid).count() == 0
    return db.get(models.Account, aid)


class TestSegmentedVATDeclaration:
    """2026-06-17 切换一般纳税人：Q2 小规模与 6 月一般纳税人按身份边界分段。"""

    def test_q2_and_june_split_without_overlap_or_gap(self, client, db):
        _switch_identity(client, db)
        _out_invoice(client, db, "OUT-SEG-BEFORE", date(2026, 3, 31), Decimal("9999"), Decimal("0.01"))
        _out_invoice(client, db, "OUT-SEG-Q2-START", date(2026, 4, 1), Decimal("1000"), Decimal("0.01"))
        _out_invoice(client, db, "OUT-SEG-Q2-END", date(2026, 6, 16), Decimal("2000"), Decimal("0.01"))
        _out_invoice(client, db, "OUT-SEG-JUNE-START", date(2026, 6, 17), Decimal("3000"), Decimal("0.06"))
        _out_invoice(client, db, "OUT-SEG-JUNE-END", date(2026, 6, 30), Decimal("4000"), Decimal("0.06"))
        _out_invoice(client, db, "OUT-SEG-AFTER", date(2026, 7, 1), Decimal("5000"), Decimal("0.06"))

        q2 = client.post("/api/tax/declare", json={"period": "2026-Q2"}, headers=HEADERS)
        assert q2.status_code == 200, q2.text
        q2_data = q2.json()["data"]
        assert q2_data["taxpayer_type"] == "small_scale"
        assert q2_data["period_start"] == "2026-04-01"
        assert q2_data["period_end"] == "2026-06-16"
        assert Decimal(str(q2_data["total_revenue_l1"])) == Decimal("3000.00")

        june = client.post("/api/tax/declare", json={"period": "2026-06"}, headers=HEADERS)
        assert june.status_code == 200, june.text
        june_data = june.json()["data"]
        assert june_data["taxpayer_type"] == "general"
        assert june_data["period_start"] == "2026-06-17"
        assert june_data["period_end"] == "2026-06-30"
        assert Decimal(str(june_data["total_revenue_l1"])) == Decimal("7000.00")
        assert q2_data["period_end"] < june_data["period_start"]

class TestCarryForwardAtSwitch:
    """留抵只看到切换前一日，切换当日归新的一般纳税人属期。"""

    def test_carry_forward_uses_day_before_switch(self, client, db):
        _switch_identity(client, db)
        _assert_historical_fixture(client, db)
        ledger = db.query(models_finance.Ledger).filter(
            models_finance.Ledger.account_uid == db.get(models.Account, 1).ledger_uid).one()
        input_account = db.query(models_finance.LedgerAccount).filter_by(
            ledger_id=ledger.id, code="222102").one()
        for day, amount in ((date(2026, 6, 16), Decimal("100.00")),
                            (date(2026, 6, 17), Decimal("50.00"))):
            move = models_finance.AccountMove(
                ledger_id=ledger.id, name=f"TEST-CF-{day.isoformat()}",
                move_type="test", date_l1=day, state="draft")
            db.add(move)
            db.flush()
            db.add(models_finance.AccountMoveLine(
                move_id=move.id, ledger_account_id=input_account.id,
                debit_l2=amount, credit_l2=Decimal("0"), amount_residual_l2=amount))
            contra = db.query(models_finance.LedgerAccount).filter_by(
                ledger_id=ledger.id, code="2202").one()
            db.add(models_finance.AccountMoveLine(move_id=move.id, ledger_account_id=contra.id,
                debit_l2=Decimal("0"), credit_l2=amount, amount_residual_l2=-amount))
            db.flush()
            move.state = "posted"
        db.commit()

        june = client.post("/api/tax/declare", json={"period": "2026-06"}, headers=HEADERS)
        assert june.status_code == 200, june.text
        assert Decimal(str(june.json()["data"]["carry_forward_l1"])) == Decimal("100.00")


class TestDraftTaxMoveNotDeclared:
    """draft 税务凭证不进申报数：留抵快照只按已过账凭证计算。"""

    def test_draft_input_move_not_in_carry_forward(self, client, db):
        _switch_identity(client, db)
        _assert_historical_fixture(client, db)
        ledger = db.query(models_finance.Ledger).filter(
            models_finance.Ledger.account_uid == db.get(models.Account, 1).ledger_uid).one()
        input_account = db.query(models_finance.LedgerAccount).filter_by(
            ledger_id=ledger.id, code="222102").one()
        for day, amount, state in ((date(2026, 6, 16), Decimal("30.00"), "draft"),
                                   (date(2026, 6, 16), Decimal("100.00"), "posted")):
            move = models_finance.AccountMove(
                ledger_id=ledger.id, name=f"TEST-CF-{state}-{day.isoformat()}",
                move_type="test", date_l1=day, state="draft")
            db.add(move)
            db.flush()
            db.add(models_finance.AccountMoveLine(
                move_id=move.id, ledger_account_id=input_account.id,
                debit_l2=amount, credit_l2=Decimal("0"), amount_residual_l2=amount))
            contra = db.query(models_finance.LedgerAccount).filter_by(
                ledger_id=ledger.id, code="2202").one()
            db.add(models_finance.AccountMoveLine(move_id=move.id, ledger_account_id=contra.id,
                debit_l2=Decimal("0"), credit_l2=amount, amount_residual_l2=-amount))
            db.flush()
            if state == "posted":
                move.state = "posted"
        db.commit()

        june = client.post("/api/tax/declare", json={"period": "2026-06"}, headers=HEADERS)
        assert june.status_code == 200, june.text
        assert Decimal(str(june.json()["data"]["carry_forward_l1"])) == Decimal("100.00")


class TestMonthPeriodOnSmallScale:
    """月度格式不再默认一般纳税人。"""

    def test_month_period_on_small_scale_identity_is_rejected(self, client, db):
        resp = client.post("/api/tax/declare", json={"period": "2026-03"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"


class TestExplicitTypeConflict:
    """显式类型与身份解析结果冲突时必须报错。"""

    def test_explicit_general_type_on_q2_is_rejected(self, client, db):
        _switch_identity(client, db)
        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q2", "taxpayer_type": "general",
        }, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"


class TestQuarterAfterFullSwitch:
    """身份全是一般纳税人的季度不再按格式当小规模申报。"""

    def test_quarter_after_full_switch_is_rejected(self, client, db):
        _switch_identity(client, db, effective_date=date(2026, 1, 1))
        resp = client.post("/api/tax/declare", json={"period": "2026-Q1"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"


class TestPendingDeclarationWindow:
    """待申报属期按身份历史生成，区间按边界截断。"""

    def test_pending_periods_follow_identity_boundaries(self, client, db, calendar_2026):
        _switch_identity(client, db)

        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        items = resp.json()
        q2 = next(item for item in items if item["period"] == "2026-Q2")
        june = next(item for item in items if item["period"] == "2026-06")
        assert q2["period_start"] == "2026-04-01"
        assert q2["period_end"] == "2026-06-16"
        assert q2["taxpayer_type"] == "small_scale"
        assert june["period_start"] == "2026-06-17"
        assert june["period_end"] == "2026-06-30"
        assert june["taxpayer_type"] == "general"
        assert q2["period_end"] < june["period_start"]
        assert "2026-Q3" not in {item["period"] for item in items}


class TestLegacyVATDeclaration:
    """已保存快照不改写金额与区间，接口只标旧口径。"""

    def test_old_snapshot_is_marked_legacy_and_unchanged(self, client, db):
        _switch_identity(client, db)
        _assert_historical_fixture(client, db)
        old = models_finance.VATDeclaration(
                  verification_status='pending',
            account_id=1, period="2026-Q2", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("123.45"), output_tax_l1=Decimal("1.23"),
            input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("1.23"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 4, 1), period_end=date(2026, 5, 31),
            snapshot_at=datetime(2026, 6, 1, 9, 0),
        )
        current = models_finance.VATDeclaration(
                      verification_status='pending',
            account_id=1, period="2026-07", taxpayer_type="general",
            total_revenue_l1=Decimal("200.00"), output_tax_l1=Decimal("12.00"),
            input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("12.00"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 7, 1), period_end=date(2026, 7, 31),
            snapshot_at=datetime(2026, 8, 1, 9, 0),
        )
        db.add_all([old, current])
        db.commit()

        resp = client.get("/api/tax/declarations", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        rows = {row["period"]: row for row in resp.json()}
        assert rows["2026-Q2"]["legacy_period"] is True
        assert rows["2026-Q2"]["period_start"] == "2026-04-01"
        assert rows["2026-Q2"]["period_end"] == "2026-05-31"
        assert Decimal(str(rows["2026-Q2"]["total_revenue_l1"])) == Decimal("123.45")
        assert rows["2026-07"]["legacy_period"] is False

        db.expire_all()
        saved = db.query(models_finance.VATDeclaration).filter_by(
            account_id=1, period="2026-Q2").one()
        assert saved.period_start == date(2026, 4, 1)
        assert saved.period_end == date(2026, 5, 31)
        assert saved.total_revenue_l1 == Decimal("123.45")


def _vat_snapshot(client, db, period, taxpayer_type, start, end, payable):
    _assert_historical_fixture(client, db)
    row = models_finance.VATDeclaration(
              verification_status='pending',
        account_id=1, period=period, taxpayer_type=taxpayer_type,
        total_revenue_l1=Decimal("1000.00"), output_tax_l1=Decimal("10.00"),
        input_tax_l1=Decimal("0.00"), vat_payable_l1=payable,
        carry_forward_l1=Decimal("0.00"), period_start=start, period_end=end,
        snapshot_at=datetime(2026, 7, 1, 9, 0),
    )
    db.add(row)
    db.commit()
    return row


def _tax_payment(client, db, amount, tax_type, tax_period, day=datetime(2026, 7, 10)):
    # Only old unattributed payment samples; never attach an unknown tax payment to a version.
    assert tax_type is None and tax_period is None
    _assert_historical_fixture(client, db)
    db.add(models.Payment(
        account_id=1, payment_type="tax", settled_entity_type="tax_payable",
        settled_entity_id=0, amount_l1=amount, payment_date_l1=day,
        tax_type=tax_type, tax_period=tax_period,
    payment_method='company',
    withholding_tax_amount_l1=0,
    ))
    db.commit()


def _status(client, period, tax_type=None):
    params = {"period": period}
    if tax_type:
        params["tax_type"] = tax_type
    return client.get("/api/tax/declaration-status", params=params, headers=HEADERS)


class TestStatusHistoricalIdentity:
    """历史月度查询按历史身份归入季度，不读当前类型。"""

    def test_historical_month_and_quarter_agree(self, client, db):
        _switch_identity(client, db)
        _vat_snapshot(client, db, "2026-Q1", "small_scale",
                      date(2026, 1, 1), date(2026, 3, 31), Decimal("123.45"))

        month = _status(client, "2026-03", "vat")
        quarter = _status(client, "2026-Q1", "vat")
        assert month.status_code == 200, month.text
        assert quarter.status_code == 200, quarter.text
        assert len(month.json()) == 1
        assert len(quarter.json()) == 1
        for row in (month.json()[0], quarter.json()[0]):
            assert row["period"] == "2026-Q1"
            assert row["status"] == "已申报未缴"
            assert row["period_start"] == "2026-01-01"
            assert row["period_end"] == "2026-03-31"
            assert row["taxpayer_type"] == "small_scale"
            assert Decimal(str(row["declared_amount"])) == Decimal("123.45")


class TestStatusSwitchSegments:
    """切换月/切换季返回小规模季度段与一般纳税人月度段。"""

    def test_switch_month_and_quarter_return_same_two_segments(self, client, db):
        _switch_identity(client, db)

        for period in ("2026-06", "2026-Q2"):
            resp = _status(client, period)
            assert resp.status_code == 200, resp.text
            rows = resp.json()

            vat = [row for row in rows if row["tax_type"] == "vat"]
            assert [(row["period"], row["period_start"], row["period_end"],
                    row["taxpayer_type"]) for row in vat] == [
                ("2026-Q2", "2026-04-01", "2026-06-16", "small_scale"),
                ("2026-06", "2026-06-17", "2026-06-30", "general"),
            ]
            surcharge = [row for row in rows if row["tax_type"] == "surcharge"]
            assert [row["period"] for row in surcharge] == ["2026-Q2", "2026-06"]
            assert [(row["period_start"], row["period_end"]) for row in surcharge] == [
                ("2026-04-01", "2026-06-16"), ("2026-06-17", "2026-06-30")]

            income = [row for row in rows if row["tax_type"] == "income_tax"]
            assert len(income) == 1
            assert income[0]["period"] == "2026-Q2"
            assert income[0]["period_start"] == "2026-04-01"
            assert income[0]["period_end"] == "2026-06-30"
            assert income[0]["taxpayer_type"] is None

            keys = [(row["tax_type"], row["period"]) for row in rows]
            assert len(keys) == len(set(keys))


class TestStatusSegmentAmounts:
    """两段申报的金额与缴款状态各自独立。"""

    def test_segments_keep_their_own_amounts_and_status(self, client, db):
        _switch_identity(client, db)
        _vat_snapshot(client, db, "2026-Q2", "small_scale",
                      date(2026, 4, 1), date(2026, 6, 16), Decimal("30.00"))
        _vat_snapshot(client, db, "2026-06", "general",
                      date(2026, 6, 17), date(2026, 6, 30), Decimal("420.00"))
        bank_id = TestAnnualIncomeTaxDeclaration()._seed_bank(client)
        payment = client.post("/api/payments", headers=HEADERS, json={
            "payment_type": "tax", "related_entity_type": "tax_payable", "related_entity_id": 0,
            "payment_method": "company", "withholding_tax_amount": 0, "amount": "30.00",
            "payment_date": "2026-07-10", "tax_type": "vat", "tax_period": "2026-Q2",
            "bank_account_id": bank_id, "idempotency_key": "segmented-actual-vat-payment",
        })
        assert payment.status_code == 200, payment.text
        db.expire_all()
        assert db.get(models.Payment, payment.json()["data"]["id"]).tax_declaration_id == db.query(
            models_finance.VATDeclaration).filter_by(account_id=1, period="2026-Q2").one().id

        resp = _status(client, "2026-06", "vat")
        assert resp.status_code == 200, resp.text
        by_period = {row["period"]: row for row in resp.json()}
        assert by_period["2026-Q2"]["status"] == "已缴清"
        assert Decimal(str(by_period["2026-Q2"]["declared_amount"])) == Decimal("30.00")
        assert by_period["2026-06"]["status"] == "已申报未缴"
        assert Decimal(str(by_period["2026-06"]["declared_amount"])) == Decimal("420.00")
        assert Decimal(str(by_period["2026-06"]["remaining_amount"])) == Decimal("420.00")
        linked = db.get(models.Payment, payment.json()["data"]["id"])
        db.load_history((linked, {"tax_declaration_id": None}))
        before = _business_rows(db)
        unknown = _status(client, "2026-06", "vat")
        assert unknown.status_code == 200, unknown.text
        by_period = {row["period"]: row for row in unknown.json()}
        assert by_period["2026-Q2"]["status"] == "申报版本待核"
        assert by_period["2026-Q2"]["remaining_amount"] is None
        assert Decimal(str(by_period["2026-Q2"]["paid_amount"])) == Decimal("30.00")
        assert Decimal(str(by_period["2026-06"]["remaining_amount"])) == Decimal("420.00")
        assert _business_rows(db) == before


class TestStatusCadenceAfterSwitch:
    """切换后一般纳税人按月、所得税按季。"""

    def test_monthly_vat_and_quarterly_income_tax(self, client, db):
        _switch_identity(client, db)

        vat = _status(client, "2026-07", "vat")
        assert vat.status_code == 200, vat.text
        assert len(vat.json()) == 1
        row = vat.json()[0]
        assert row["period"] == "2026-07"
        assert row["period_start"] == "2026-07-01"
        assert row["period_end"] == "2026-07-31"
        assert row["taxpayer_type"] == "general"

        income = _status(client, "2026-07", "income_tax")
        assert income.status_code == 200, income.text
        assert [(row["period"], row["period_start"], row["period_end"])
                for row in income.json()] == [("2026-Q3", "2026-07-01", "2026-09-30")]


class TestStatusMultiSwitchRejected:
    """同一属期内身份多次切换，无法给出唯一申报区间。"""

    def test_quarter_with_multiple_switches_is_rejected(self, client, db):
        _switch_identity(client, db, effective_date=date(2026, 6, 10))
        _change_identity(client, db, "small_scale", date(2026, 6, 20))

        resp = _status(client, "2026-06")
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "多次切换" in error["message"]


class TestStatusUnknownIdentity:
    """身份不明时拒绝猜测。"""

    def test_unknown_identity_returns_409(self, client, db):
        account = _account_without_history(client, db)
        resp = client.get("/api/tax/declaration-status", params={"period": "2026-06"},
                          headers=make_headers("user", account.id))
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"


@pytest.mark.parametrize("period", ["2026-13", "2026-Q5", "2026-1", "abc", "2026-00"])
def test_invalid_period_returns_422(client, period):
    resp = _status(client, period)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


class TestStatusUnattributedOnce:
    """多段返回时未归属缴款行只出现一次。"""

    def test_unattributed_row_is_not_repeated_per_segment(self, client, db):
        _switch_identity(client, db)
        _tax_payment(client, db, Decimal("5.00"), None, None)
        _tax_payment(client, db, Decimal("7.00"), None, None)

        resp = _status(client, "2026-06")
        assert resp.status_code == 200, resp.text
        rows = [row for row in resp.json() if row["tax_type"] == "unattributed"]
        assert len(rows) == 1
        assert rows[0]["unattributed_payment_count"] == 2
        assert Decimal(str(rows[0]["paid_amount"])) == Decimal("12.00")


class TestIdentityUnknownBlocks:
    """身份不明时申报与待办给出可读阻断，不 500。"""

    def test_declare_returns_readable_block(self, client, db):
        account = _account_without_history(client, db)
        resp = client.post("/api/tax/declare", json={"period": "2026-Q2"},
                           headers=make_headers("user", account.id))
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
        assert "补录" in error["message"]

    def test_pending_returns_readable_block_not_500(self, client, db):
        account = _account_without_history(client, db)
        resp = client.get("/api/tax/pending-declarations",
                          headers=make_headers("user", account.id))
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"

    def test_business_todos_lists_identity_backfill(self, client, db):
        account = _account_without_history(client, db)
        resp = client.get("/api/business-todos", params={"as_of": "2026-10-24"},
                          headers=make_headers("user", account.id))
        assert resp.status_code == 200, resp.text
        task = next(item for item in resp.json()["items"]
                    if item["kind"] == "taxpayer_identity")
        assert "补录" in task["title"] + task["reason"]


# Golden 案例（#133）：3 张 1% 专票，票面税额合计 71.28；
# 小规模分段重算 7128.72×1%=71.2872 → ROUND_HALF_UP → 71.29，与票面合计差 0.01。
GOLDEN_INVOICE_REVENUE = Decimal("2376.24")
GOLDEN_INVOICE_TAX = Decimal("23.76")
GOLDEN_TAX_TOTAL = Decimal("71.28")
GOLDEN_SUGGESTED = Decimal("71.29")
GOLDEN_DECLARED = Decimal("71.28")


def _seed_golden_invoices(client, db):
    for i in range(3):
        _out_invoice(client, db, f"SPEC-GOLDEN-{i}", date(2026, 1, 10),
                     GOLDEN_INVOICE_REVENUE, Decimal("0.01"),
                     invoice_type="special", tax=GOLDEN_INVOICE_TAX)


class TestVATDeclaredFacts:
    """#133 增值税申报事实双轨：实际申报数 + 来源 + 申报日期。

    申报/重建入口可选录入实际申报数（declared_vat_l1）；系统计算值
    vat_payable_l1 保留为建议值、不被覆盖。verified 按 declared_vat_l1
    有无判定（缴款基准由它切换）；declared_at/source_evidence 是辅助证据。
    """

    def test_declare_with_actual_amount_keeps_suggestion(self, client, fresh_db):
        """Golden：录入实际申报数 71.28 → 建议 71.29 不被覆盖，两值并列、已核实。"""
        _seed_golden_invoices(client, fresh_db)
        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
            "declared_at": "2026-04-15",
            "source_evidence": "申报及缴款查询页",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert Decimal(str(data["vat_payable_l1"])) == GOLDEN_SUGGESTED, "系统计算值保留为建议值"
        assert Decimal(str(data["declared_vat_l1"])) == GOLDEN_DECLARED, "实际申报数独立落库"
        assert Decimal(str(data["output_tax_l1"])) == GOLDEN_TAX_TOTAL
        assert data["verification_status"] == "verified"
        assert data["declared_at"] == "2026-04-15T00:00:00"
        assert data["source_evidence"] == "申报及缴款查询页"

        rows = client.get("/api/tax/declarations", headers=HEADERS).json()
        row = next(r for r in rows if r["period"] == "2026-Q1")
        assert Decimal(str(row["vat_payable_l1"])) == GOLDEN_SUGGESTED
        assert Decimal(str(row["declared_vat_l1"])) == GOLDEN_DECLARED
        assert row["vat_declared_at"] == "2026-04-15T00:00:00"
        assert row["vat_verification_status"] == "verified"
        assert row["vat_source_evidence"] == "申报及缴款查询页"

    def test_declare_without_actual_amount_stays_pending_and_legacy(self, client, fresh_db):
        """缺证：declared_vat_l1 留空 + 待核，建议值照常锁定（现状回归）。"""
        _seed_golden_invoices(client, fresh_db)
        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declared_vat_l1"] is None
        assert data["verification_status"] == "pending"
        assert data["declared_at"] is None
        assert data["source_evidence"] == ""
        assert Decimal(str(data["vat_payable_l1"])) == GOLDEN_SUGGESTED

        row = fresh_db.query(models_finance.VATDeclaration).filter_by(
            account_id=1, period="2026-Q1").one()
        assert row.declared_vat_l1 is None
        assert row.verification_status == "pending"
        assert row.created_at is not None, "录入时间由 created_at 独立保留"

    def test_declared_at_optional_when_amount_present(self, client, fresh_db):
        """只填实际申报数：核实对象是数（verified），申报日期可空另行补录。"""
        _seed_golden_invoices(client, fresh_db)
        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
            "source_evidence": "申报及缴款查询页",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["verification_status"] == "verified"
        assert data["declared_at"] is None
        assert Decimal(str(data["declared_vat_l1"])) == GOLDEN_DECLARED

    def test_status_row_pairs_suggestion_with_declared(self, client, fresh_db):
        """申报状态并列建议与实际：declared_amount=实际（缴款基准），suggested_amount=建议。"""
        _seed_golden_invoices(client, fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
        }, headers=HEADERS)
        assert vat.status_code == 200, vat.text
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2026-Q1", "tax_type": "vat"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        row = resp.json()[0]
        assert Decimal(str(row["declared_amount"])) == GOLDEN_DECLARED
        assert Decimal(str(row["suggested_amount"])) == GOLDEN_SUGGESTED
        assert Decimal(str(row["remaining_amount"])) == GOLDEN_DECLARED
        assert row["status"] == "已申报未缴"

    def test_correction_legacy_q1_row_via_force_redeclare(self, client, fresh_db):
        """存量待核正式更正：保留旧原件，71.29 建议与 71.28 实报双轨。"""
        _seed_golden_invoices(client, fresh_db)
        _assert_historical_fixture(client, fresh_db)
        old = models_finance.VATDeclaration(
            verification_status="pending",
            account_id=1, period="2026-Q1", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("7128.72"), output_tax_l1=Decimal("71.28"),
            output_tax_semantics="invoice_tax_total",
            input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("71.29"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
            snapshot_at=datetime(2026, 4, 7, 9, 0), created_at=datetime(2026, 4, 7, 9, 0),
        )
        fresh_db.add(old)
        fresh_db.commit()
        old_id = old.id

        body = {
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28, "declared_at": "2026-04-15",
            "source_evidence": "合成申报及缴款查询页",
        }
        _assert_version_rejected(client, fresh_db, "/api/tax/declare", body,
                                 params={"force": True})
        body.update(expected_current_id=old_id, revision_reason="合成取得原回执订正")
        resp = client.post("/api/tax/declare", params={"force": True}, json=body, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert Decimal(str(data["vat_payable_l1"])) == GOLDEN_SUGGESTED
        assert Decimal(str(data["declared_vat_l1"])) == GOLDEN_DECLARED
        assert data["verification_status"] == "verified"

        fresh_db.expire_all()
        prior, current = fresh_db.query(models_finance.VATDeclaration).filter_by(
            account_id=1, period="2026-Q1").order_by(models_finance.VATDeclaration.id).all()
        assert prior.id == old_id and not prior.is_current and prior.declared_vat_l1 is None
        assert prior.created_at == datetime(2026, 4, 7, 9, 0) and prior.verification_status == "pending"
        assert current.is_current and current.supersedes_id == prior.id
        assert current.declared_vat_l1 == GOLDEN_DECLARED
        assert prior.vat_payable_l1 == current.vat_payable_l1 == GOLDEN_SUGGESTED
        assert current.source_evidence == body["source_evidence"]
        assert [row["id"] for row in _version_rows(client, "vat", "2026-Q1")] == [prior.id, current.id]
        before = _business_rows(fresh_db)
        replay = client.post("/api/tax/declare", params={"force": True}, json=body, headers=HEADERS)
        assert replay.status_code == 200 and replay.json()["data"]["id"] == current.id, replay.text
        assert replay.json()["data"]["replayed"] and _business_rows(fresh_db) == before


class TestSurchargeBasePrefersDeclared:
    """附加税计税依据快照双轨：有实际申报数快照实际数（依法实际缴纳口径，
    与缴款基准同一切换规则），缺证回落建议值。

    Golden 取 Q1 真实形状：三张 1% 专票逐张开票税额合计 71.28，系统按
    不含税合计一次舍入的建议值 71.29——基数若抄建议值，附加税快照就带出
    0.01 假差异。
    """

    def test_base_snapshots_declared_when_present(self, client, fresh_db):
        """有实际申报数：基数快照 71.28，不是建议值 71.29。"""
        _seed_golden_invoices(client, fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, period="2026-Q1")
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert Decimal(str(data["vat_payable_l1"])) == GOLDEN_DECLARED, \
            "计税依据快照实际申报数，不抄建议值"

        row = _surcharge_rows(client)["2026-Q1"]
        assert Decimal(str(row["vat_payable_l1"])) == GOLDEN_DECLARED

    def test_base_falls_back_to_suggestion_without_declared(self, client, fresh_db):
        """缺证：基数回落建议值（现状回归，与缴款基准回落同一规则）。"""
        _seed_golden_invoices(client, fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, period="2026-Q1")
        assert resp.status_code in (200, 201), resp.text

        row = _surcharge_rows(client)["2026-Q1"]
        assert Decimal(str(row["vat_payable_l1"])) == GOLDEN_SUGGESTED

    def test_new_surcharge_payment_requires_current_vat_basis(self, client, fresh_db):
        _seed_golden_invoices(client, fresh_db)
        period = "2026-Q1"
        original_vat = client.post("/api/tax/declare", headers=HEADERS, json={
            "period": period, "taxpayer_type": "small_scale", "declared_vat_l1": 71.28,
        })
        assert original_vat.status_code == 200, original_vat.text
        vat_id = original_vat.json()["data"]["id"]
        original_surcharge = _declare_surcharge(client, period=period)
        assert original_surcharge.status_code == 200, original_surcharge.text
        source = original_surcharge.json()["data"]
        assert source["vat_declaration_id"] == vat_id

        corrected_vat = client.post("/api/tax/declare?force=true", headers=HEADERS, json={
            "period": period, "taxpayer_type": "small_scale",
            "declared_vat_l1": 81.28, "expected_current_id": vat_id,
            "revision_reason": "合成税局更正回执", "source_evidence": "同属期新的官方VAT回执",
        })
        assert corrected_vat.status_code == 200, corrected_vat.text
        new_vat = corrected_vat.json()["data"]["id"]
        assert new_vat != vat_id
        status_response = _status(client, period, "surcharge")
        assert status_response.status_code == 200, status_response.text
        status = status_response.json()[0]
        assert status["basis_review_required"] and status["remaining_amount"] is None
        assert status["basis_review_reason"] == "vat_declaration_version_changed"
        assert status["debit_lines"] == []

        payload = {
            "payment_type": "tax", "related_entity_type": "tax_payable", "related_entity_id": 0,
            "amount": str(source["total"]), "payment_method": "private_advance",
            "advancer_name": "合成垫付人", "withholding_tax_amount": 0,
            "tax_type": "surcharge", "tax_period": period, "payment_date": "2026-07-10T00:00:00",
            "idempotency_key": "surcharge-verified-basis",
        }
        before = _business_rows(fresh_db)
        rejected = client.post("/api/payments", json=payload, headers=HEADERS)
        assert rejected.status_code == 422, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["basis_review_reason"] == status["basis_review_reason"]
        assert error["data"]["declaration_id"] == source["id"]
        assert _business_rows(fresh_db) == before

        # A new explicit surcharge version is a legitimate basis, not an
        # invented link or a rewrite of the original source.
        corrected_surcharge = _declare_surcharge(
            client, period=period, expected_current_id=source["id"],
            revision_reason="合成核实新VAT依据", source_evidence="合成附加税更正回执",
            vat_declaration_id=new_vat,
        )
        assert corrected_surcharge.status_code == 200, corrected_surcharge.text
        latest = corrected_surcharge.json()["data"]
        assert latest["vat_declaration_id"] == new_vat and latest["id"] != source["id"]
        status = _status(client, period, "surcharge").json()[0]
        assert not status["basis_review_required"]
        paid = client.post("/api/payments", json={**payload, "amount": str(latest["total"])}, headers=HEADERS)
        assert paid.status_code == 200, paid.text
        fresh_db.expire_all()
        payment = fresh_db.get(models.Payment, get_entity_id(paid.json()))
        assert payment.tax_declaration_id == latest["id"]
        assert payment.amount_l1 == Decimal(str(latest["total"]))
        assert payment.payment_method == "private_advance" and payment.bank_transaction_id is None
        assert fresh_db.query(models_finance.AccountMove).filter_by(
            source_type="payment", source_id=payment.id, state="posted", is_reversal=False,
        ).count() == 1
        assert fresh_db.get(models_finance.SurchargeDeclaration, source["id"]).vat_declaration_id == vat_id
        status = _status(client, period, "surcharge").json()[0]
        assert not status["basis_review_required"] and status["status"] == "已缴清"

    def test_rebuild_refreshes_base_to_declared(self, client, fresh_db):
        """冲红重建重取快照：申报数后补，重建一次基数即随实际数走。"""
        _seed_golden_invoices(client, fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        first = _declare_surcharge(client, period="2026-Q1")
        assert first.status_code in (200, 201), first.text
        assert Decimal(str(first.json()["data"]["vat_payable_l1"])) == GOLDEN_SUGGESTED

        vat_id, surcharge_id = vat.json()["data"]["id"], first.json()["data"]["id"]
        vat2 = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28, "expected_current_id": vat_id,
            "revision_reason": "合成取得原VAT实际回执",
            "declared_at": "2026-04-15",
            "source_evidence": "申报及缴款查询页",
        }, headers=HEADERS)
        assert vat2.status_code in (200, 201), vat2.text

        body = {"period": "2026-Q1", "urban_construction_tax_l1": 16.00,
                "education_surcharge_l1": 6.81, "local_education_surcharge_l1": 4.54,
                "expected_current_id": surcharge_id, "revision_reason": "合成重新核实附加税",
                "source_evidence": "合成附加税正式更正回执"}
        before = _business_rows(fresh_db)
        refused = client.post("/api/tax/surcharge-declaration", json=body, headers=HEADERS)
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "VALIDATION_ERROR"
        assert refused.json()["error"]["data"]["original_vat_declaration_id"] == vat_id
        assert _business_rows(fresh_db) == before
        second = _declare_surcharge(client, **{**body, "vat_declaration_id": vat2.json()["data"]["id"]})
        assert second.status_code == 200, second.text
        assert second.json()["data"]["posted"] == "reverse_and_rebuild"

        from models_finance import SurchargeDeclaration
        fresh_db.expire_all()
        prior, declared = fresh_db.query(SurchargeDeclaration).filter_by(
            account_id=1, period="2026-Q1").order_by(SurchargeDeclaration.id).all()
        assert not prior.is_current and prior.vat_declaration_id == vat_id
        assert prior.vat_payable_l1 == GOLDEN_SUGGESTED
        assert declared.is_current and declared.supersedes_id == prior.id
        assert declared.vat_declaration_id == vat2.json()["data"]["id"]
        assert declared.vat_payable_l1 == GOLDEN_DECLARED, "明确新依据才采用实际申报数"


def _declare_surcharge(client, period="2026-Q2", **extra):
    body = {
        "period": period,
        "urban_construction_tax_l1": 15.89,
        "education_surcharge_l1": 6.81,
        "local_education_surcharge_l1": 4.54,
    }
    body.update(extra)
    return client.post("/api/tax/surcharge-declaration", json=body, headers=HEADERS)


def _surcharge_rows(client):
    resp = client.get("/api/tax/surcharge-declarations", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return {row["period"]: row for row in resp.json()}


@pytest.fixture
def fresh_db(fresh_tables, db):
    """现有隔离 fixture 管理 DDL；真实 HTTP 始终使用正式受保护应用引擎。"""
    yield db


class TestSurchargeDeclaredAtEvidence:
    """#132 附加税实际申报日期（declared_at）与证据来源。

    declared_at 可空：缺证留空并标待核（pending）；传了则用传入值（verified）。
    created_at 始终是录入时间，与实际申报日可区分。
    凭证日期维持属期期末口径不变。
    """

    def test_declare_with_declared_at_and_evidence_is_verified(self, client, fresh_db):
        """传 declared_at + 来源 → 申报日落库、已核实，且 ≠ 录入时间。"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale"}, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, declared_at="2026-01-07",
                                  source_evidence="申报查询页，状态=已核实")
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declared_at"] == "2026-01-07T00:00:00"
        assert data["verification_status"] == "verified"
        assert data["source_evidence"] == "申报查询页，状态=已核实"

        row = _surcharge_rows(client)["2026-Q2"]
        assert row["declared_at"] == "2026-01-07T00:00:00"
        assert row["verification_status"] == "verified"
        assert row["created_at"][:10] != "2026-01-07", "created_at 是录入时间，不能被 declared_at 顶掉"

    def test_declare_without_evidence_stays_null_and_pending(self, client, fresh_db):
        """缺证：declared_at 留空 + 待核，不再回填录入时间伪值。"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale"}, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declared_at"] is None
        assert data["verification_status"] == "pending"

        row = _surcharge_rows(client)["2026-Q2"]
        assert row["declared_at"] is None
        assert row["verification_status"] == "pending"
        assert row["source_evidence"] == ""
        assert row["created_at"] is not None, "录入时间由 created_at 独立保留"

    def test_voucher_date_stays_period_end_regardless_of_declared_at(self, client, fresh_db):
        """凭证日期维持属期期末口径，declared_at 只落在声明行，不挪凭证。"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale"}, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, declared_at="2026-01-07")
        assert resp.status_code in (200, 201), resp.text

        from models_finance import AccountMove, VATDeclaration
        vat_row = fresh_db.query(VATDeclaration).filter_by(
            account_id=1, period="2026-Q2").one()
        moves = fresh_db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == False,
        ).all()
        assert moves, "附加税凭证应已过账"
        # 默认账本 2026 全年小规模：Q2 属期期末 = 06-30（日历季末）
        assert vat_row.period_end == date(2026, 6, 30)
        assert {m.date_l1 for m in moves} == {vat_row.period_end}, \
            f"凭证日期应维持属期期末 {vat_row.period_end}，实际 {[str(m.date_l1) for m in moves]}"
        assert date(2026, 1, 7) not in {m.date_l1 for m in moves}, \
            "declared_at 只是申报事实，不得挪动凭证日期"

    def test_redeclare_reverse_rebuild_updates_evidence_and_audit(self, client, fresh_db):
        """重复录入：金额变 → 冲红+重建；证据字段随最新申报全量更新；审计留痕。"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale"}, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        first = _declare_surcharge(client, declared_at="2026-01-07",
                                   source_evidence="申报查询页")
        assert first.status_code in (200, 201), first.text

        first_id = first.json()["data"]["id"]
        before = _business_rows(fresh_db)
        rejected = _declare_surcharge(client, urban_construction_tax_l1=16.00)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["data"]["current_declaration_id"] == first_id
        assert _business_rows(fresh_db) == before
        second = _declare_surcharge(client, urban_construction_tax_l1=16.00,
                                    education_surcharge_l1=6.81,
                                    local_education_surcharge_l1=4.54,
                                    expected_current_id=first_id,
                                    revision_reason="合成金额订正取得凭证，实际申报日期待核",
                                    source_evidence="合成正式更正凭据")
        assert second.status_code in (200, 201), second.text
        assert second.json()["data"]["posted"] == "reverse_and_rebuild"
        data = second.json()["data"]
        assert data["declared_at"] is None, "重建时未传 declared_at → 清空 + 待核"
        assert data["verification_status"] == "pending"

        row = _surcharge_rows(client)["2026-Q2"]
        assert row["declared_at"] is None
        assert row["verification_status"] == "pending"
        assert row["source_evidence"] == "合成正式更正凭据"
        assert Decimal(str(row["urban_construction_tax_l1"])) == Decimal("16.00")

        from models_finance import AccountMove, SurchargeDeclaration
        fresh_db.expire_all()
        prior, declared = fresh_db.query(SurchargeDeclaration).filter_by(
            account_id=1, period="2026-Q2").order_by(SurchargeDeclaration.id).all()
        assert prior.id == first_id and not prior.is_current
        assert prior.declared_at == datetime(2026, 1, 7) and prior.source_evidence == "申报查询页"
        assert declared.is_current and declared.supersedes_id == prior.id
        assert declared.declared_at is None and declared.created_at is not None

        reversals = fresh_db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == True,
        ).all()
        assert len(reversals) == 1, "金额变更应冲红唯一旧凭证"
        original = fresh_db.query(AccountMove).filter_by(
            source_type="tax_surcharge", tax_declaration_id=prior.id, is_reversal=False).one()
        assert reversals[0].reversed_entry_id == original.id
        assert reversals[0].tax_declaration_id == declared.id
        latest_live = fresh_db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == False,
        ).order_by(AccountMove.id.desc()).first()
        assert latest_live.tax_declaration_id == declared.id
        assert Decimal(str(latest_live.amount_total_l2)) == Decimal("27.35"), \
            "重建后的最新正向凭证应等于新申报总额 16.00+6.81+4.54"

        logs = fresh_db.query(models.OperationLog).filter(
            models.OperationLog.entity_type == "surcharge_declaration",
            models.OperationLog.operation == "correct",
            models.OperationLog.entity_id == declared.id,
        ).all()
        assert logs, "冲红+重建应留审计日志"

    def test_declaration_status_driven_by_amounts_not_declared_at(self, client, fresh_db):
        """申报日/待核字段不改变申报-缴款状态机，状态仍由金额与缴款派生。"""
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q2", "taxpayer_type": "small_scale"}, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, declared_at="2026-01-07")
        assert resp.status_code in (200, 201), resp.text

        status = _status(client, "2026-Q2", "surcharge")
        assert status.status_code == 200, status.text
        row = status.json()[0]
        assert row["status"] == "已申报未缴"
        assert Decimal(str(row["declared_amount"])) == Decimal("27.24")

    def test_backfill_legacy_rows_via_rebuild_entry(self, client, fresh_db):
        """四期真实税源/凭证，历史录入日期伪值只追加明确更正，不删除原件。"""
        _switch_identity(client, fresh_db)
        legacy_rows = [
            ("2025-Q4", "small_scale", Decimal("15.89"), Decimal("6.81"),
             Decimal("4.54"), datetime(2026, 1, 8, 10, 30)),
            ("2026-Q1", "small_scale", Decimal("0.00"), Decimal("0.00"),
             Decimal("0.00"), datetime(2026, 4, 7, 9, 0)),
            ("2026-Q2", "small_scale", Decimal("15.89"), Decimal("6.81"),
             Decimal("4.54"), datetime(2026, 7, 6, 9, 0)),
            ("2026-06", "general", Decimal("3.20"), Decimal("1.40"),
             Decimal("0.90"), datetime(2026, 7, 6, 9, 30)),
        ]
        changes = []
        declarations = {}
        for period, taxpayer, urban, edu, local, fake_time in legacy_rows:
            vat = client.post("/api/tax/declare", headers=HEADERS, json={
                "period": period, "taxpayer_type": taxpayer})
            assert vat.status_code == 200, vat.text
            first = _declare_surcharge(client, period=period, urban_construction_tax_l1=str(urban),
                education_surcharge_l1=str(edu), local_education_surcharge_l1=str(local))
            assert first.status_code == 200, first.text
            row = fresh_db.get(models_finance.SurchargeDeclaration, first.json()["data"]["id"])
            assert row.vat_declaration_id == vat.json()["data"]["id"]
            declarations[period] = (row.id, row.vat_declaration_id)
            changes.append((row, {"declared_at": fake_time, "created_at": fake_time}))
        # Reproduce historical fake date in a new isolated, schema-verified history copy.
        fresh_db.load_history(*changes)
        vouchers_before = dict(_business_rows(fresh_db))["account_moves"]
        lines_before = dict(_business_rows(fresh_db))["account_move_lines"]

        # No automatic overwrite, even for an amount-identical correction.
        for period, _, urban, edu, local, fake_time in legacy_rows:
            prior_id, vat_id = declarations[period]
            before = _business_rows(fresh_db)
            bad = _declare_surcharge(client, period=period, urban_construction_tax_l1=str(urban),
                education_surcharge_l1=str(edu), local_education_surcharge_l1=str(local),
                expected_current_id=prior_id)
            assert bad.status_code == 422, bad.text
            assert bad.json()["error"]["code"] == "VALIDATION_ERROR"
            assert _business_rows(fresh_db) == before

            evidence = "合成原申报查询页，状态=已核实" if period == "2025-Q4" else "合成核对资料，原实际申报日期仍未知"
            corrected = _declare_surcharge(client, period=period, urban_construction_tax_l1=str(urban),
                education_surcharge_l1=str(edu), local_education_surcharge_l1=str(local),
                expected_current_id=prior_id, vat_declaration_id=vat_id,
                revision_reason="合成识别历史录入时间并非申报日期", source_evidence=evidence,
                **({"declared_at": "2026-01-07"} if period == "2025-Q4" else {}))
            assert corrected.status_code == 200, corrected.text
            assert corrected.json()["data"]["posted"] == "no_change"
            fresh_db.expire_all()
            prior = fresh_db.get(models_finance.SurchargeDeclaration, prior_id)
            current = fresh_db.get(models_finance.SurchargeDeclaration, corrected.json()["data"]["id"])
            assert not prior.is_current and prior.declared_at == prior.created_at == fake_time
            assert current.is_current and current.supersedes_id == prior.id
            assert prior.vat_declaration_id == current.vat_declaration_id == vat_id
            assert current.total_l1 == prior.total_l1 == urban + edu + local
            assert current.source_evidence == evidence
            assert current.created_at != fake_time
            assert current.declared_at == (datetime(2026, 1, 7) if period == "2025-Q4" else None)
            assert current.verification_status == ("verified" if period == "2025-Q4" else "pending")
            history = _version_rows(client, "surcharge", period)
            assert [item["id"] for item in history] == [prior_id, current.id]
        after = dict(_business_rows(fresh_db))
        assert after["account_moves"] == vouchers_before and after["account_move_lines"] == lines_before
        api_rows = _surcharge_rows(client)
        assert set(api_rows) == {row[0] for row in legacy_rows}
        assert api_rows["2025-Q4"]["declared_at"] == "2026-01-07T00:00:00"
        assert api_rows["2026-Q1"]["declared_at"] is None
        assert api_rows["2026-Q1"]["verification_status"] == "pending"

    def test_historical_surcharge_without_vat_source_cannot_guess_new_basis(self, client, fresh_db):
        """原测试历史 VAT ID=0 不是合法自动更正依据，不可仅凭属期猜关联。"""
        vat = client.post("/api/tax/declare", headers=HEADERS,
                          json={"period": "2026-Q2", "taxpayer_type": "small_scale"})
        assert vat.status_code == 200, vat.text
        first = _declare_surcharge(client)
        assert first.status_code == 200, first.text
        row = fresh_db.get(models_finance.SurchargeDeclaration, first.json()["data"]["id"])
        prior_id = row.id
        fresh_db.load_history((row, {"vat_declaration_id": 0}))
        before = _business_rows(fresh_db)
        result = _declare_surcharge(client, expected_current_id=prior_id,
            revision_reason="合成历史待核", source_evidence="合成原附加税申请")
        assert result.status_code == 422, result.text
        assert result.json()["error"]["code"] == "VALIDATION_ERROR"
        assert result.json()["error"]["data"]["original_vat_declaration_id"] == 0
        assert _business_rows(fresh_db) == before
