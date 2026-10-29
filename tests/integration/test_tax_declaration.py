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
        """录入附加税后，待办状态验证"""
        resp = client.get("/api/tax/pending-declarations", headers=HEADERS)
        assert resp.status_code == 200
        items = resp.json()
        q2 = next((it for it in items if it["period"] == "2026-Q2"), None)
        if q2 is None:
            pytest.skip("2026-Q2 not in pending list (may be completed)")
        assert q2["surcharge_declared"] is True
        assert q2["status"] == "surcharge_declared"


class TestIncomeTaxDeclaration:
    """企业所得税预缴申报快照 + 缴款归属状态"""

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