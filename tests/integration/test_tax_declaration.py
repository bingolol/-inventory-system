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
    ))
    db.commit()


class TestNewAccountBaseline:
    """网页建账默认今天时，当期属期仍可用。"""

    def test_new_account_current_period_status_and_pending(self, client, db):
        code = f"NEW-BASELINE-{uuid.uuid4().hex[:8]}"
        created = client.post("/api/accounts", json={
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
        """同一期间重复提交 VAT 申报 → 409"""
        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q2",
            "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 409

    def test_pending_declarations_returns_list(self, client):
        """查询待申报期间 → 返回列表"""
        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        assert isinstance(items, list)
        assert len(items) >= 1, "待申报列表不应为空"

    def test_list_declarations_contains_q2(self, client):
        """查询已申报列表 → 包含 Q2"""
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
        assert data["data"]["posted"] in ("new", "no_change"), f"expected new or no_change, got {data['data']['posted']}"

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
        resp = client.post("/api/tax/income-tax-declaration", json={
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["declaration"]["period"] == "2026-Q3"
        assert Decimal(str(data["declaration"]["declared_prepaid_cumulative_l1"])) == Decimal("0")
        assert Decimal(str(data["declaration"]["tax_supplement_l1"])) == Decimal("0")

    def test_duplicate_income_tax_declaration_fails(self, client):
        resp = client.post("/api/tax/income-tax-declaration", json={
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text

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
            "period": "2026-Q3",
            "declared_prepaid_cumulative": 0,
        }, headers=HEADERS)
        assert resp.status_code in (200, 201), resp.text
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        assert len([row for row in listed if row["period"] == "2026-Q3"]) == 1


def _account_without_history(db, code=None):
    account = models.Account(name="无身份账本", code=code or f"no-identity-{uuid.uuid4().hex[:8]}",
                             type="company", taxpayer_type_l3="small_scale")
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
                move_type="test", date_l1=day, state="posted")
            db.add(move)
            db.flush()
            db.add(models_finance.AccountMoveLine(
                move_id=move.id, ledger_account_id=input_account.id,
                debit_l2=amount, credit_l2=Decimal("0"), amount_residual_l2=amount))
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
            account_id=1, period="2026-Q2", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("123.45"), output_tax_l1=Decimal("1.23"),
            input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("1.23"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 4, 1), period_end=date(2026, 5, 31),
            snapshot_at=datetime(2026, 6, 1, 9, 0),
        )
        current = models_finance.VATDeclaration(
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
        account_id=1, payment_type="tax", related_entity_type="tax_payable",
        related_entity_id=0, amount_l1=amount, payment_date_l1=day,
        tax_type=tax_type, tax_period=tax_period,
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