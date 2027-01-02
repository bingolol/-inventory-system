"""任务A：所得税官方申报事实录入口径（方案§2 验收逐条）。

口径：官方字段（actual_tax_payable / declared_prepaid_cumulative / reduction_amount /
tax_supplement）传入即原样保存为外部申报事实；系统测算只在 system_estimate 单列，
不参与官方字段核验，也不顶替未录入的官方列——缺项保持 NULL 标待核。
公式核验只用同一份官方申报的对应字段：应补＝累计实际应纳−累计已预缴−特定业务预缴
（季度 A200000 第32行；年度 A100000 第38行＝第36行−第37行，不套季度字段集）。
明确的 0 是有效事实；负应补退按原表语义（多缴/退税）保存。
"""
from datetime import date
from decimal import Decimal

import pytest

import models
import models_finance
from helpers import extract_data, make_headers

HEADERS = make_headers("user")

# 模拟账套三季度官方申报事实（api-evidence.jsonl income-2026-Q3）
Q3_FACTS = {
    "actual_tax_payable": "381.81",
    "declared_prepaid_cumulative": "6.39",
    "tax_supplement": "375.42",
    "reduction_amount": "1527.24",
    "special_business_prepaid": "0",
}


def _ledger(db):
    return db.query(models_finance.Ledger).filter(
        models_finance.Ledger.code == "test").one()


def _move(db, day, lines, name):
    ledger = _ledger(db)
    move = models_finance.AccountMove(
        ledger_id=ledger.id, name=name, move_type="manual",
        date_l1=day, state="draft")
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        la = db.query(models_finance.LedgerAccount).filter(
            models_finance.LedgerAccount.ledger_id == ledger.id,
            models_finance.LedgerAccount.code == code).one()
        db.add(models_finance.AccountMoveLine(
            move_id=move.id, ledger_account_id=la.id,
            debit_l2=Decimal(debit), credit_l2=Decimal(credit)))
    db.flush()
    move.state = "posted"
    db.commit()


def _profit(db, day, revenue, cost, name):
    _move(db, day, [("1122", revenue, "0"), ("6001", "0", revenue)], f"{name}-收入")
    _move(db, day, [("6401", cost, "0"), ("1405", "0", cost)], f"{name}-成本")


def _declare(client, period, **overrides):
    payload = {"period": period, "special_business_prepaid": 0}
    payload.update(overrides)
    return client.post("/api/tax/income-tax-declaration", json=payload,
                       headers=HEADERS)


def _amount(value):
    return Decimal(str(value))


def _row_of(db, period):
    return db.query(models_finance.IncomeTaxDeclaration).filter(
        models_finance.IncomeTaxDeclaration.period == period,
        models_finance.IncomeTaxDeclaration.is_current.is_(True)).one()


class TestOfficialFactsSaveVerbatim:
    """官方事实原样保存：系统测算再不同也保存成功，测算变化不改已保存金额。"""

    def test_q3_official_facts_save_despite_different_system_estimate(self, client, db):
        # 累计利润远超官方申报口径 → 系统测算累计应纳 ≠ 官方 381.81
        _profit(db, date(2026, 3, 20), "40000", "4000", "Q1")
        _profit(db, date(2026, 6, 20), "10000", "1000", "Q2")
        _profit(db, date(2026, 9, 20), "90000", "0", "Q3")

        resp = _declare(client, "2026-Q3", **Q3_FACTS)
        assert resp.status_code in (200, 201), resp.text
        data = extract_data(resp.json())
        decl = data["declaration"]

        # 官方四字段 + 特定业务预缴逐分原样
        assert _amount(decl["actual_tax_payable_l1"]) == Decimal("381.81")
        assert _amount(decl["declared_prepaid_cumulative_l1"]) == Decimal("6.39")
        assert _amount(decl["tax_supplement_l1"]) == Decimal("375.42")
        assert _amount(decl["reduction_amount_l1"]) == Decimal("1527.24")
        assert _amount(decl["special_business_prepaid_l1"]) == Decimal("0")
        # 第27行＝官方实际应纳+官方减免；累计列＝官方累计实际应纳
        assert _amount(decl["tax_payable_l1"]) == Decimal("1909.05")
        assert _amount(decl["cumulative_actual_tax_payable_l1"]) == Decimal("381.81")
        # 官方字段齐全：公式按官方字段自洽核验通过
        assert data["official_fact_check"]["formula_verified"] is True
        assert data["official_fact_check"]["missing_official_fields"] == []
        # 系统测算照算照返回，且与官方申报不同、差异保留不凑平
        system_actual = _amount(data["system_estimate"]["actual_tax_payable"])
        assert system_actual != Decimal("381.81")
        assert _amount(data["differences"]["system_vs_declared_tax_payable"]) == (
            Decimal("381.81") - system_actual)

    def test_saved_official_amounts_survive_later_estimate_changes(self, client, db, fresh_tables):
        _profit(db, date(2026, 9, 20), "90000", "0", "Q3")
        resp = _declare(client, "2026-Q3", **Q3_FACTS)
        assert resp.status_code in (200, 201), resp.text

        # 申报后账面利润再增（系统测算变化），已保存官方申报金额不变
        _profit(db, date(2026, 9, 25), "50000", "0", "Q3-补")
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2026-Q3")
        assert _amount(row["actual_tax_payable_l1"]) == Decimal("381.81")
        assert _amount(row["declared_prepaid_cumulative_l1"]) == Decimal("6.39")
        assert _amount(row["tax_supplement_l1"]) == Decimal("375.42")
        assert _amount(row["reduction_amount_l1"]) == Decimal("1527.24")
        assert _amount(row["cumulative_actual_tax_payable_l1"]) == Decimal("381.81")
        assert row["fact_source"] == "official"


class TestMissingOfficialFieldsStayNull:
    """官方字段缺失保持为空：不补本期数、系统值或 0；明确 0 仍是有效事实。"""

    def test_only_supplement_zero_rest_missing(self, client, db):
        resp = _declare(client, "2026-Q2", tax_supplement="0")
        assert resp.status_code in (200, 201), resp.text
        decl = extract_data(resp.json())["declaration"]

        # 明确 0 保存为 0
        assert _amount(decl["tax_supplement_l1"]) == Decimal("0")
        # 其余官方字段缺 → 库里为 NULL，不是 0 也不是系统值
        row = _row_of(db, "2026-Q2")
        assert row.actual_tax_payable_l1 is None
        assert row.declared_prepaid_cumulative_l1 is None
        assert row.reduction_amount_l1 is None
        assert row.cumulative_actual_tax_payable_l1 is None
        assert row.tax_payable_l1 is None
        # 响应同步为 null，并标注缺了哪项、哪项核验未完成
        assert decl["actual_tax_payable_l1"] is None
        assert decl["declared_prepaid_cumulative_l1"] is None
        assert decl["reduction_amount_l1"] is None
        assert decl["cumulative_actual_tax_payable_l1"] is None
        assert decl["tax_payable_l1"] is None
        check = extract_data(resp.json())["official_fact_check"]
        assert check["formula_verified"] is False
        assert set(check["missing_official_fields"]) == {
            "actual_tax_payable", "declared_prepaid_cumulative", "reduction_amount"}
        assert "公式核验未完成" in check["unverified_reason"]

        # 读侧标注缺项待核
        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        notes = next(r for r in listed if r["period"] == "2026-Q2")["caliber_notes"]
        for field in ("actual_tax_payable_l1", "declared_prepaid_cumulative_l1",
                      "reduction_amount_l1", "cumulative_actual_tax_payable_l1",
                      "tax_payable_l1"):
            assert "缺项待核" in notes[field], (field, notes[field])
        assert "第32行" in notes["tax_supplement_l1"]

    def test_explicit_zero_prepaid_stays_zero(self, client, db):
        resp = _declare(client, "2026-Q1", declared_prepaid_cumulative="0")
        assert resp.status_code in (200, 201), resp.text
        row = _row_of(db, "2026-Q1")
        assert row.declared_prepaid_cumulative_l1 == Decimal("0.00")
        assert row.actual_tax_payable_l1 is None

        # 应补事实缺失（本行未传 tax_supplement）→ 申报状态派生标缺项待核，
        # 缴款基准与剩余应缴保持未知，不拿 0 或系统值顶替
        status = client.get("/api/tax/declaration-status", params={
            "period": "2026-Q1", "tax_type": "income_tax"}, headers=HEADERS).json()[0]
        assert status["status"] == "缺项待核"
        assert status["declared_amount"] is None
        assert status["remaining_amount"] is None

    def test_negative_supplement_saved_as_refund_semantics(self, client, db):
        # 官方字段自洽：100 − 150 − 0 = −50（多缴/退税），负数按原表语义保存
        resp = _declare(client, "2026-Q3", actual_tax_payable="100.00",
                        declared_prepaid_cumulative="150.00",
                        tax_supplement="-50.00")
        assert resp.status_code in (200, 201), resp.text
        row = _row_of(db, "2026-Q3")
        assert row.tax_supplement_l1 == Decimal("-50.00")
        assert row.actual_tax_payable_l1 == Decimal("100.00")


class TestOfficialFieldConsistency:
    """公式核验只用官方字段：官方字段自相矛盾 → 拒绝；缺项不抛错不补值。"""

    def test_contradictory_official_fields_rejected(self, client, db):
        before = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        resp = _declare(client, "2026-Q3", actual_tax_payable="381.81",
                        declared_prepaid_cumulative="6.39",
                        tax_supplement="375.41")
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "第32行" in error["message"]
        assert "381.81" in error["message"] and "375.41" in error["message"]
        assert "STOP_RETRYING" in error["ai_instruction"]
        # 拒绝即不落快照
        after = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        assert len(after) == len(before)

    def test_annual_contradiction_rejected_with_annual_row_label(self, client):
        resp = _declare(client, "2026", actual_tax_payable="87.84",
                        declared_prepaid_cumulative="0",
                        tax_supplement="87.83")
        assert resp.status_code == 422, resp.text
        assert "A100000 第38行" in resp.json()["error"]["message"]

    def test_annual_official_facts_save_with_annual_rows(self, client):
        resp = _declare(client, "2026", actual_tax_payable="87.84",
                        declared_prepaid_cumulative="0",
                        tax_supplement="87.84",
                        reduction_amount="351.34")
        assert resp.status_code in (200, 201), resp.text
        decl = extract_data(resp.json())["declaration"]
        assert _amount(decl["tax_supplement_l1"]) == Decimal("87.84")
        assert _amount(decl["tax_payable_l1"]) == Decimal("439.18")
        assert _amount(decl["cumulative_actual_tax_payable_l1"]) == Decimal("87.84")

        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        notes = next(r for r in listed if r["period"] == "2026")["caliber_notes"]
        # 年度按 A100000 原表行次核验，不套季度表字段集
        assert "A100000（现行表样）第36行" in notes["actual_tax_payable_l1"]
        assert "A100000（现行表样）第38行" in notes["tax_supplement_l1"]
        assert "外部申报事实" in notes["actual_tax_payable_l1"]


class TestOverrideProtection:
    """重复请求无 force 409；force 覆盖删旧留审计，官方金额按新申报原样替换。

    两个属期各验一次：季度属期走 A200000 第32行，年度属期（period=2024）
    走 A100000 第38行——后者是 `_parse_quarter_period` 的另一条分支，
    输入差异必须保留，所以并表而不是删掉年度那条。
    """

    @pytest.mark.parametrize("period, facts, expected_supplement, supplement_is_null", [
        pytest.param(
            "2026-Q3", Q3_FACTS, "375.42", False,
            id="季度属期-A200000-第32行"),
        pytest.param(
            "2024",
            {"special_business_prepaid": 0, "actual_tax_payable": "87.84",
             "declared_prepaid_cumulative": "0", "reduction_amount": "0"},
            "87.84", True,
            id="年度属期-A100000-第38行-未录应补保持NULL"),
    ])
    def test_duplicate_409_and_force_keeps_audit(self, client, db, period, facts,
                                                 expected_supplement, supplement_is_null):
        first = _declare(client, period, **facts)
        assert first.status_code in (200, 201), first.text
        old_id = extract_data(first.json())["declaration"]["id"]

        dup = _declare(client, period, **facts)
        assert dup.status_code == 409, dup.text
        assert dup.json()["error"]["code"] == "DECLARATION_OVERRIDE_CONFIRM_REQUIRED"

        forced = client.post("/api/tax/income-tax-declaration?force=true", json={
            "period": period, **facts,
            "expected_current_id": old_id, "revision_reason": "核对官方申报原件",
            "source_evidence": "更正后的申报查询页",
        }, headers=HEADERS)
        assert forced.status_code in (200, 201), forced.text
        logs = db.query(models.OperationLog).filter_by(
            entity_type="income_tax_declaration").all()
        new_id = extract_data(forced.json())["declaration"]["id"]
        assert any(row.operation == "create" and row.entity_id == old_id for row in logs)
        assert any(row.operation == "correct" and row.entity_id == new_id
                   and row.business_source["original_declaration_id"] == old_id for row in logs)
        old = db.get(models_finance.IncomeTaxDeclaration, old_id)
        assert old is not None and not old.is_current
        # The new version retains official facts; the original remains immutable.
        row = _row_of(db, period)
        if supplement_is_null:
            assert row.tax_supplement_l1 is None, "未录官方应补必须保持 NULL"
        else:
            assert row.tax_supplement_l1 == Decimal(expected_supplement)
        assert row.source_evidence == "更正后的申报查询页"


class TestLegacySnapshotMarkedPendingVerify:
    """旧快照不批量认定官方事实：读侧标旧口径待核，不改历史数据。"""

    def test_legacy_row_marked_old_caliber_on_read(self, client, db):
        db.add(models_finance.IncomeTaxDeclaration(
            account_id=1, period="2025-Q4", period_start=date(2025, 10, 1),
            period_end=date(2025, 12, 31), income_type="general",
            operating_revenue_l1=Decimal("0"), operating_cost_l1=Decimal("0"),
            tax_and_surcharge_l1=Decimal("0"), operating_expenses_l1=Decimal("0"),
            actual_profit_l1=Decimal("0"), tax_rate_l1=Decimal("0.2500"),
            tax_payable_l1=Decimal("169.88"), reduction_amount_l1=Decimal("0"),
            actual_tax_payable_l1=Decimal("169.88"),
            cumulative_actual_tax_payable_l1=Decimal("169.88"),
            declared_prepaid_cumulative_l1=Decimal("0"),
            special_business_prepaid_l1=Decimal("0"),
            tax_supplement_l1=Decimal("169.88"),
        ))
        db.commit()

        listed = client.get("/api/tax/income-tax-declarations", headers=HEADERS).json()
        row = next(r for r in listed if r["period"] == "2025-Q4")
        assert row["fact_source"] is None
        notes = row["caliber_notes"]
        for field in ("actual_tax_payable_l1", "declared_prepaid_cumulative_l1",
                      "tax_supplement_l1", "cumulative_actual_tax_payable_l1"):
            assert "旧口径待核" in notes[field], (field, notes[field])
        # 数值原样保留，不改历史数据
        assert _amount(row["actual_tax_payable_l1"]) == Decimal("169.88")


class TestReadSideKeepsMissingAsUnknown:
    """快照读侧：缺官方列展示未知/缺项待核，不补 0、不拿系统值顶替。"""

    def test_check_summary_keeps_none_for_missing_official_fields(self, client, db):
        _profit(db, date(2026, 9, 20), "90000", "0", "Q3")
        resp = _declare(client, "2026-Q3", tax_supplement="0")
        assert resp.status_code in (200, 201), resp.text

        check = client.get("/api/tax/check", params={"period": "2026-09"},
                           headers=HEADERS)
        assert check.status_code == 200, check.text
        summary = check.json()["income_tax_summary"]
        # 官方实际应纳/累计已预缴未录入 → None，不拿系统测算顶替
        assert summary["declared_tax_payable"] is None
        assert summary["declared_prepaid_cumulative"] is None
        # 明确录入的 0 是事实，原样展示
        assert _amount(summary["declared_tax_supplement"]) == Decimal("0.00")
        # 系统测算单列不受影响
        assert summary["system_estimated_tax_payable"] is not None

    def test_payment_differences_keeps_unknown_for_missing_supplement(self, client, db, fresh_tables):
        resp = _declare(client, "2026-Q3", declared_prepaid_cumulative="0")
        assert resp.status_code in (200, 201), resp.text

        payload = client.get("/api/tax/payment-differences", headers=HEADERS).json()
        row = next(r for r in payload["rows"]
                   if r["tax_type"] == "income_tax" and r["period"] == "2026-Q3")
        assert row["declared_amount"] is None
        assert row["difference"] is None
        assert row["status"] == "declaration_incomplete"
        assert "缺项待核" in row["status_label"]
