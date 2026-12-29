"""税务申报声明 集成测试 — TDD tracer bullet"""

import uuid
from datetime import date, datetime

import pytest
from decimal import Decimal

import models
import models_finance
from helpers import get_entity_id, make_headers
from services.taxpayer_history import record_type_change

HEADERS = make_headers("user")


def _switch_identity(db, effective_date=date(2026, 6, 17)):
    account = db.query(models.Account).filter(models.Account.id == 1).one()
    record_type_change(db, account, "general",
                       effective_date=effective_date, basis="税务事项通知书")
    db.commit()
    return account


def _out_invoice(db, invoice_no, issue_date, revenue, rate):
    tax = (revenue * rate).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="out",
        invoice_type="ordinary", tax_rate_l1=rate,
        amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    ))
    db.commit()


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

    def test_pending_shows_surcharge_declared(self, client):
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


class TestIncomeTaxDeclaration:
    """企业所得税预缴申报快照 + 缴款归属状态

    类内用例按序构成场景链：第一条建 2026-Q3 申报，后续用例（重复 409、
    列表、缴款状态）断言都建立在该申报已存在之上；full 层以 loadscope
    分发保证类内顺序，单独抽跑某条会因缺前置数据而红。
    """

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
        resp = client.get("/api/tax/income-tax-declarations", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert [row["period"] for row in resp.json()] == ["2026-Q3"]

    def test_declaration_status_derived(self, client):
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
        resp = client.get("/api/tax/declaration-status", params={"period": "2026-Q3"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert {"vat", "surcharge", "income_tax"} <= {row["tax_type"] for row in rows}

    def test_force_replaces_income_tax_snapshot(self, client):
        resp = client.post("/api/tax/income-tax-declaration?force=true", json={
            "special_business_prepaid": 0,
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        assert len([row for row in listed if row["period"] == "2026-Q3"]) == 1
        # force 重建只传了预缴事实：未录入官方列保持 NULL 缺项待核
        row = next(r for r in listed if r["period"] == "2026-Q3")
        assert row["tax_supplement_l1"] is None
        assert row["fact_source"] == "official"


class TestAnnualIncomeTaxDeclaration:
    """所得税年度属期（汇算清缴）：快照、缴款基准精确匹配、缴款闸门（#221 A 方案）

    用例各自 force 重建所需快照，不依赖类内顺序。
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
        }, headers=HEADERS)
        if response.status_code == 409:
            # 同类前序用例已建同日期期初余额，银行余额已就位，直接复用
            assert response.json()["error"]["code"] in (
                "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED",
                "OPENING_BALANCE_REBUILD_BLOCKED",
            ), response.text
            # 余额在前序用例建的账户上，回有钱的那个账户
            funded = [row for row in client.get("/api/bank-accounts", headers=HEADERS).json()["items"]
                      if row["account_number"] == "6222600000000101"]
            return max(funded, key=lambda row: Decimal(str(row["balance"])))["id"]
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

    def test_annual_income_tax_payment_passes_gate(self, client):
        """缴款闸扩为季度或年度：tax_period=YYYY 的所得税缴款可过闸并落账。"""
        resp = self._declare_annual(client)
        assert resp.status_code in (200, 201), resp.text
        bank_id = self._seed_bank(client)
        payment = client.post("/api/payments", json={
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "100.00",
            "payment_date": "2026-10-15T00:00:00",
            "tax_type": "income_tax",
            "tax_period": "2026",
            "bank_account_id": bank_id,
            "description": "虚构年度汇算清缴缴款",
        }, headers=HEADERS)
        assert payment.status_code in (200, 201), payment.text
        record = get_entity_id(payment.json())
        assert record is not None
        assert payment.json()["data"]["tax_period"] == "2026"

    def test_annual_duplicate_payment_blocked(self, client):
        """年度属期与季度同一重复闸：已缴清后再缴按 DUPLICATE_TAX_PAYMENT 拒绝。"""
        # 类级库里前序用例已缴清 2026 属期；换一个年度，本用例才有自己的首笔缴款
        resp = self._declare_annual(client, period="2025")
        assert resp.status_code in (200, 201), resp.text
        bank_id = self._seed_bank(client)
        payload = {
            "payment_method": "company", "withholding_tax_amount": 0,
            "payment_type": "tax",
            "related_entity_type": "tax_payable",
            "related_entity_id": 0,
            "amount": "100.00",
            "payment_date": "2025-10-15T00:00:00",
            "tax_type": "income_tax",
            "tax_period": "2025",
            "bank_account_id": bank_id,
        }
        first = client.post("/api/payments", json=payload, headers=HEADERS)
        assert first.status_code in (200, 201), first.text
        # 换金额避免被付款层自动幂等键按同一内容重放接住（先例
        # test_private_advance_tax_payment.py:1009），让重复缴款闸真正触发
        duplicate = client.post("/api/payments", json={**payload, "amount": "0.01"},
                                headers=HEADERS)
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["error"]["code"] == "DUPLICATE_TAX_PAYMENT"


def _account_without_history(db, code=None):
    account = models.Account(name="无身份账本", code=code or f"no-identity-{uuid.uuid4().hex[:8]}",
                             type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)
    db.commit()
    return account


class TestSegmentedVATDeclaration:
    """2026-06-17 切换一般纳税人：Q2 小规模与 6 月一般纳税人按身份边界分段。"""

    def test_q2_and_june_split_without_overlap_or_gap(self, client, db):
        _switch_identity(db)
        _out_invoice(db, "OUT-SEG-BEFORE", date(2026, 3, 31), Decimal("9999"), Decimal("0.01"))
        _out_invoice(db, "OUT-SEG-Q2-START", date(2026, 4, 1), Decimal("1000"), Decimal("0.01"))
        _out_invoice(db, "OUT-SEG-Q2-END", date(2026, 6, 16), Decimal("2000"), Decimal("0.01"))
        _out_invoice(db, "OUT-SEG-JUNE-START", date(2026, 6, 17), Decimal("3000"), Decimal("0.06"))
        _out_invoice(db, "OUT-SEG-JUNE-END", date(2026, 6, 30), Decimal("4000"), Decimal("0.06"))
        _out_invoice(db, "OUT-SEG-AFTER", date(2026, 7, 1), Decimal("5000"), Decimal("0.06"))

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
        _switch_identity(db)
        ledger = db.query(models_finance.Ledger).filter(
            models_finance.Ledger.code == "test").one()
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
            db.flush()
            move.state = "posted"
        db.commit()

        june = client.post("/api/tax/declare", json={"period": "2026-06"}, headers=HEADERS)
        assert june.status_code == 200, june.text
        assert Decimal(str(june.json()["data"]["carry_forward_l1"])) == Decimal("100.00")


class TestDraftTaxMoveNotDeclared:
    """draft 税务凭证不进申报数：留抵快照只按已过账凭证计算。"""

    def test_draft_input_move_not_in_carry_forward(self, client, db):
        _switch_identity(db)
        ledger = db.query(models_finance.Ledger).filter(
            models_finance.Ledger.code == "test").one()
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
        _switch_identity(db)
        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q2", "taxpayer_type": "general",
        }, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"


class TestQuarterAfterFullSwitch:
    """身份全是一般纳税人的季度不再按格式当小规模申报。"""

    def test_quarter_after_full_switch_is_rejected(self, client, db):
        _switch_identity(db, effective_date=date(2026, 1, 1))
        resp = client.post("/api/tax/declare", json={"period": "2026-Q1"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VAT_PERIOD_TYPE_MISMATCH"


class TestPendingDeclarationWindow:
    """待申报属期按身份历史生成，区间按边界截断。"""

    def test_pending_periods_follow_identity_boundaries(self, client, db):
        _switch_identity(db)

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
        _switch_identity(db)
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


def _vat_snapshot(db, period, taxpayer_type, start, end, payable):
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


def _tax_payment(db, amount, tax_type, tax_period, day=datetime(2026, 7, 10)):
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
        _switch_identity(db)
        _vat_snapshot(db, "2026-Q1", "small_scale",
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
        _switch_identity(db)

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
        _switch_identity(db)
        _vat_snapshot(db, "2026-Q2", "small_scale",
                      date(2026, 4, 1), date(2026, 6, 16), Decimal("30.00"))
        _vat_snapshot(db, "2026-06", "general",
                      date(2026, 6, 17), date(2026, 6, 30), Decimal("420.00"))
        _tax_payment(db, Decimal("30.00"), "vat", "2026-Q2")

        resp = _status(client, "2026-06", "vat")
        assert resp.status_code == 200, resp.text
        by_period = {row["period"]: row for row in resp.json()}
        assert by_period["2026-Q2"]["status"] == "已缴清"
        assert Decimal(str(by_period["2026-Q2"]["declared_amount"])) == Decimal("30.00")
        assert by_period["2026-06"]["status"] == "已申报未缴"
        assert Decimal(str(by_period["2026-06"]["declared_amount"])) == Decimal("420.00")
        assert Decimal(str(by_period["2026-06"]["remaining_amount"])) == Decimal("420.00")


class TestStatusCadenceAfterSwitch:
    """切换后一般纳税人按月、所得税按季。"""

    def test_monthly_vat_and_quarterly_income_tax(self, client, db):
        _switch_identity(db)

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
        _switch_identity(db, effective_date=date(2026, 6, 10))
        account = db.query(models.Account).filter(models.Account.id == 1).one()
        record_type_change(db, account, "small_scale",
                           effective_date=date(2026, 6, 20), basis="再次变更")
        db.commit()

        resp = _status(client, "2026-06")
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "多次切换" in error["message"]


class TestStatusUnknownIdentity:
    """身份不明时拒绝猜测。"""

    def test_unknown_identity_returns_409(self, client, db):
        account = _account_without_history(db)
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
        _switch_identity(db)
        _tax_payment(db, Decimal("5.00"), None, None)
        _tax_payment(db, Decimal("7.00"), None, None)

        resp = _status(client, "2026-06")
        assert resp.status_code == 200, resp.text
        rows = [row for row in resp.json() if row["tax_type"] == "unattributed"]
        assert len(rows) == 1
        assert rows[0]["unattributed_payment_count"] == 2
        assert Decimal(str(rows[0]["paid_amount"])) == Decimal("12.00")


class TestIdentityUnknownBlocks:
    """身份不明时申报与待办给出可读阻断，不 500。"""

    def test_declare_returns_readable_block(self, client, db):
        account = _account_without_history(db)
        resp = client.post("/api/tax/declare", json={"period": "2026-Q2"},
                           headers=make_headers("user", account.id))
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
        assert "补录" in error["message"]

    def test_pending_returns_readable_block_not_500(self, client, db):
        account = _account_without_history(db)
        resp = client.get("/api/tax/pending-declarations",
                          headers=make_headers("user", account.id))
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"

    def test_business_todos_lists_identity_backfill(self, client, db):
        account = _account_without_history(db)
        resp = client.get("/api/business-todos", params={"as_of": "2026-10-24"},
                          headers=make_headers("user", account.id))
        assert resp.status_code == 200, resp.text
        task = next(item for item in resp.json()["items"]
                    if item["kind"] == "taxpayer_identity")
        assert "补录" in task["title"] + task["reason"]


def _special_invoice(db, invoice_no, issue_date, revenue, rate, tax):
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="out",
        invoice_type="special", tax_rate_l1=rate,
        amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    ))
    db.commit()


# Golden 案例（#133）：3 张 1% 专票，票面税额合计 71.28；
# 小规模分段重算 7128.72×1%=71.2872 → ROUND_HALF_UP → 71.29，与票面合计差 0.01。
GOLDEN_INVOICE_REVENUE = Decimal("2376.24")
GOLDEN_INVOICE_TAX = Decimal("23.76")
GOLDEN_TAX_TOTAL = Decimal("71.28")
GOLDEN_SUGGESTED = Decimal("71.29")
GOLDEN_DECLARED = Decimal("71.28")


def _seed_golden_invoices(db):
    for i in range(3):
        _special_invoice(db, f"SPEC-GOLDEN-{i}", date(2026, 1, 10),
                         GOLDEN_INVOICE_REVENUE, Decimal("0.01"), GOLDEN_INVOICE_TAX)


class TestVATDeclaredFacts:
    """#133 增值税申报事实双轨：实际申报数 + 来源 + 申报日期。

    申报/重建入口可选录入实际申报数（declared_vat_l1）；系统计算值
    vat_payable_l1 保留为建议值、不被覆盖。verified 按 declared_vat_l1
    有无判定（缴款基准由它切换）；declared_at/source_evidence 是辅助证据。
    """

    def test_declare_with_actual_amount_keeps_suggestion(self, client, fresh_db):
        """Golden：录入实际申报数 71.28 → 建议 71.29 不被覆盖，两值并列、已核实。"""
        _seed_golden_invoices(fresh_db)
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
        _seed_golden_invoices(fresh_db)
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
        _seed_golden_invoices(fresh_db)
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
        _seed_golden_invoices(fresh_db)
        client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
        }, headers=HEADERS)
        resp = client.get("/api/tax/declaration-status", params={
            "period": "2026-Q1", "tax_type": "vat"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        row = resp.json()[0]
        assert Decimal(str(row["declared_amount"])) == GOLDEN_DECLARED
        assert Decimal(str(row["suggested_amount"])) == GOLDEN_SUGGESTED
        assert Decimal(str(row["remaining_amount"])) == GOLDEN_DECLARED
        assert row["status"] == "已申报未缴"

    def test_correction_legacy_q1_row_via_force_redeclare(self, client, fresh_db):
        """存量订正路径（隔离库镜像真实行 71.29/缺证）：force 重发带实际数 71.28+来源，
        重建后建议 71.29 与实际 71.28 并列、差异可见、不自动调平。"""
        _seed_golden_invoices(fresh_db)
        fresh_db.add(models_finance.VATDeclaration(
                         verification_status='pending',
            account_id=1, period="2026-Q1", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("7128.72"), output_tax_l1=Decimal("71.28"),
            output_tax_semantics="invoice_tax_total",
            input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("71.29"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
            snapshot_at=datetime(2026, 4, 7, 9, 0), created_at=datetime(2026, 4, 7, 9, 0),
        ))
        fresh_db.commit()

        resp = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
            "declared_at": "2026-04-15",
            "source_evidence": "申报及缴款查询页",
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert Decimal(str(data["vat_payable_l1"])) == GOLDEN_SUGGESTED
        assert Decimal(str(data["declared_vat_l1"])) == GOLDEN_DECLARED
        assert data["verification_status"] == "verified"

        fresh_db.expire_all()
        rows = fresh_db.query(models_finance.VATDeclaration).filter_by(
            account_id=1, period="2026-Q1").all()
        assert len(rows) == 1, "force 重发替换存量行，不新增"
        assert rows[0].declared_vat_l1 == GOLDEN_DECLARED
        assert rows[0].vat_payable_l1 == GOLDEN_SUGGESTED


class TestSurchargeBasePrefersDeclared:
    """附加税计税依据快照双轨：有实际申报数快照实际数（依法实际缴纳口径，
    与缴款基准同一切换规则），缺证回落建议值。

    Golden 取 Q1 真实形状：三张 1% 专票逐张开票税额合计 71.28，系统按
    不含税合计一次舍入的建议值 71.29——基数若抄建议值，附加税快照就带出
    0.01 假差异。
    """

    def test_base_snapshots_declared_when_present(self, client, fresh_db):
        """有实际申报数：基数快照 71.28，不是建议值 71.29。"""
        _seed_golden_invoices(fresh_db)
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
        _seed_golden_invoices(fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        resp = _declare_surcharge(client, period="2026-Q1")
        assert resp.status_code in (200, 201), resp.text

        row = _surcharge_rows(client)["2026-Q1"]
        assert Decimal(str(row["vat_payable_l1"])) == GOLDEN_SUGGESTED

    def test_rebuild_refreshes_base_to_declared(self, client, fresh_db):
        """冲红重建重取快照：申报数后补，重建一次基数即随实际数走。"""
        _seed_golden_invoices(fresh_db)
        vat = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert vat.status_code in (200, 201), vat.text

        first = _declare_surcharge(client, period="2026-Q1")
        assert first.status_code in (200, 201), first.text
        assert Decimal(str(first.json()["data"]["vat_payable_l1"])) == GOLDEN_SUGGESTED

        # 后补实际申报数：force 重发 VAT 带实际数
        vat2 = client.post("/api/tax/declare?force=true", json={
            "period": "2026-Q1", "taxpayer_type": "small_scale",
            "declared_vat_l1": 71.28,
            "declared_at": "2026-04-15",
            "source_evidence": "申报及缴款查询页",
        }, headers=HEADERS)
        assert vat2.status_code in (200, 201), vat2.text

        second = _declare_surcharge(client, period="2026-Q1",
                                    urban_construction_tax_l1=16.00)
        assert second.status_code in (200, 201), second.text
        assert second.json()["data"]["posted"] == "reverse_and_rebuild"

        from models_finance import SurchargeDeclaration
        fresh_db.expire_all()
        declared = fresh_db.query(SurchargeDeclaration).filter_by(
            account_id=1, period="2026-Q1").one()
        assert declared.vat_payable_l1 == GOLDEN_DECLARED, \
            "重建应重取快照，基数随实际申报数"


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
def fresh_db():
    """函数级重置隔离库。

    conftest 的 _reset_db 是 class scope，类内共享数据；本组用例各自构成
    完整申报场景（同属期会撞唯一约束），需要每条用例独立空库。
    重置逻辑与 tests/integration/conftest.py 的类级重置一致。
    """
    import database
    from database import Base, get_db, init_db
    from factories import ensure_default_account
    from main import app

    Base.metadata.drop_all(bind=database._engine)
    Base.metadata.create_all(bind=database._engine)
    init_db()
    session = database.SessionLocal()
    try:
        ensure_default_account(session)
    except Exception:
        session.close()
        raise

    def _get_db():
        db = database.SessionLocal()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _get_db
    try:
        yield session
    finally:
        session.close()
        app.dependency_overrides.clear()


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

        second = _declare_surcharge(client, urban_construction_tax_l1=16.00,
                                    education_surcharge_l1=6.81,
                                    local_education_surcharge_l1=4.54)
        assert second.status_code in (200, 201), second.text
        assert second.json()["data"]["posted"] == "reverse_and_rebuild"
        data = second.json()["data"]
        assert data["declared_at"] is None, "重建时未传 declared_at → 清空 + 待核"
        assert data["verification_status"] == "pending"

        row = _surcharge_rows(client)["2026-Q2"]
        assert row["declared_at"] is None
        assert row["verification_status"] == "pending"
        assert row["source_evidence"] == ""
        assert Decimal(str(row["urban_construction_tax_l1"])) == Decimal("16.00")

        from models_finance import AccountMove, SurchargeDeclaration
        fresh_db.expire_all()
        declared = fresh_db.query(SurchargeDeclaration).filter_by(
            account_id=1, period="2026-Q2").one()
        assert declared.declared_at is None
        assert declared.created_at is not None

        reversals = fresh_db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == True,
        ).all()
        assert reversals, "金额变更应冲红旧凭证"
        latest_live = fresh_db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == False,
        ).order_by(AccountMove.id.desc()).first()
        assert Decimal(str(latest_live.amount_total_l2)) == Decimal("27.35"), \
            "重建后的最新正向凭证应等于新申报总额 16.00+6.81+4.54"

        logs = fresh_db.query(models.OperationLog).filter(
            models.OperationLog.entity_type == "surcharge_declaration",
            models.OperationLog.operation == "update",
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
        """存量 4 行订正（镜像真实库 declared_at==created_at 伪值）走重建入口，不直改库。

        2025-Q4 带申报日+来源（金额不变 → no_change 但证据更新）；
        其余 3 期不带申报日 → 清掉伪值 + 待核；created_at 原值保留。
        """
        legacy_rows = [
            ("2025-Q4", date(2025, 12, 31), Decimal("15.89"), Decimal("6.81"),
             Decimal("4.54"), datetime(2026, 1, 8, 10, 30)),
            ("2026-Q1", date(2026, 3, 31), Decimal("0.00"), Decimal("0.00"),
             Decimal("0.00"), datetime(2026, 4, 7, 9, 0)),
            ("2026-Q2", date(2026, 6, 16), Decimal("15.89"), Decimal("6.81"),
             Decimal("4.54"), datetime(2026, 7, 6, 9, 0)),
            ("2026-06", date(2026, 6, 30), Decimal("3.20"), Decimal("1.40"),
             Decimal("0.90"), datetime(2026, 7, 6, 9, 30)),
        ]
        for period, period_end, urban, edu, local, fake_time in legacy_rows:
            fresh_db.add(models_finance.VATDeclaration(
                             verification_status='pending',
                account_id=1, period=period, taxpayer_type="small_scale",
                total_revenue_l1=Decimal("1000.00"), output_tax_l1=Decimal("10.00"),
                input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("0.00"),
                carry_forward_l1=Decimal("0.00"),
                period_start=period_end.replace(day=1), period_end=period_end,
                snapshot_at=fake_time,
            ))
            fresh_db.add(models_finance.SurchargeDeclaration(
                             verification_status='pending',
                account_id=1, period=period, vat_declaration_id=0,
                vat_payable_l1=Decimal("0.00"),
                urban_construction_tax_l1=urban, education_surcharge_l1=edu,
                local_education_surcharge_l1=local,
                total_l1=urban + edu + local,
                declared_at=fake_time, created_at=fake_time,
                notes=f"城建税 {urban}", status="posted",
            ))
        fresh_db.commit()

        # 2025-Q4：带申报日+来源，金额与存量一致 → no_change 分支也要更新证据
        resp = _declare_surcharge(client, period="2025-Q4", declared_at="2026-01-07",
                                  source_evidence="申报查询页，状态=已核实")
        assert resp.status_code in (200, 201), resp.text
        assert resp.json()["data"]["posted"] == "no_change"

        # 其余 3 期：不带申报日 → 清伪值 + 待核
        for period in ("2026-Q1", "2026-Q2", "2026-06"):
            resp = _declare_surcharge(client, period=period)
            assert resp.status_code in (200, 201), resp.text

        fresh_db.expire_all()
        rows = {r.period: r for r in fresh_db.query(models_finance.SurchargeDeclaration).filter_by(
            account_id=1).all()}
        assert set(rows) == {"2025-Q4", "2026-Q1", "2026-Q2", "2026-06"}

        q4 = rows["2025-Q4"]
        assert q4.declared_at == datetime(2026, 1, 7)
        assert q4.source_evidence == "申报查询页，状态=已核实"
        assert q4.verification_status == "verified"
        assert q4.created_at == datetime(2026, 1, 8, 10, 30), "订正只改申报事实，不动录入时间"

        for period, fake_time in (("2026-Q1", datetime(2026, 4, 7, 9, 0)),
                                  ("2026-Q2", datetime(2026, 7, 6, 9, 0)),
                                  ("2026-06", datetime(2026, 7, 6, 9, 30))):
            row = rows[period]
            assert row.declared_at is None, f"{period} 应清掉录入时间伪值"
            assert row.verification_status == "pending"
            assert row.created_at == fake_time

        # 查询输出同样可区分申报日与录入时间
        api_rows = _surcharge_rows(client)
        assert api_rows["2025-Q4"]["declared_at"] == "2026-01-07T00:00:00"
        assert api_rows["2026-Q1"]["declared_at"] is None
        assert api_rows["2026-Q1"]["verification_status"] == "pending"