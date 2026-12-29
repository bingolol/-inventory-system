"""GT-D10：申报链路与会计指引必须与实际生效口径一致。

- 小规模缺从业人数/资产总额：A200000 的 system_estimate 要带未确认标记与补录提示，
  且按 25% 出数（不是只给数字不解释）。
- 小规模人数超限：会计指引头部标签与 module_3 必须同为 25%，不能一个 5% 一个 25%。
"""
from datetime import date
from decimal import Decimal

import models
import models_finance
from helpers import extract_data, make_headers

HEADERS = make_headers()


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


def test_small_scale_missing_facts_declaration_carries_unconfirmed_marker(client, db):
    account = db.query(models.Account).first()
    account.taxpayer_type_l3 = "small_scale"
    db.commit()
    # P0-2 接线：资格真相是属期资格事实（2026 Q1 预缴口径），清空事实行即待核，
    # 不再在 Account.employee_count_l3 上做文章（G-40：缺就是缺，不用账本值顶数）。
    from tests.factories import clear_qualification_facts
    clear_qualification_facts(db, account.id)

    _move(db, date(2026, 3, 20),
          [("1122", "40000", "0"), ("6001", "0", "40000")], "Q1-收入")
    _move(db, date(2026, 3, 20),
          [("6401", "4000", "0"), ("1405", "0", "4000")], "Q1-成本")

    resp = client.post("/api/tax/income-tax-declaration", json={
        "period": "2026-Q1", "special_business_prepaid": 0}, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    data = extract_data(resp.json())
    system = data["system_estimate"]

    assert data["declaration"]["income_type"] == "general"
    # 官方字段未录入：declaration 官方列保持 NULL 缺项待核，系统测算值只在 system_estimate
    assert data["declaration"]["actual_tax_payable_l1"] is None
    assert Decimal(str(system["actual_tax_payable"])) == Decimal("9000.00")
    assert system["small_micro_unconfirmed"] is True
    # 待核缺失清单来自属期资格事实 resolver（无行 → 人数/资产/行业三项都待核）
    assert system["small_micro_missing"] == "从业人数、资产总额、行业限制判定"
    assert "按 25% 预缴" in system["reduction_item"]
    assert "补录" in system["reduction_item"]

    # 账本基础资料齐全，仍不能代替本季度的资格核实。
    from engine_income_tax import IncomeTaxEngine
    month = IncomeTaxEngine(db).calculate(account.id, "2026-03")
    assert month.qualification_status == "pending_review"
    assert month.tax_payable_l2 == Decimal("9000.00")
    params = {"year": 2026, "quarter": 1}
    report = client.get("/api/income-tax-report", params=params, headers=HEADERS)
    guide = client.get("/api/accounting-guide", params=params, headers=HEADERS)
    assert report.status_code == 200, report.text
    assert guide.status_code == 200, guide.text
    module = guide.json()["module_3_income_tax"]
    assert Decimal(report.json()["tax_amount"]) == Decimal("9000.00")
    assert module["tax_payable"] == 9000
    for result in (report.json(), module):
        assert result["small_micro_unconfirmed"] is True
        assert result["small_micro_missing"] == system["small_micro_missing"]
    assert "待核" in guide.json()["profile"]["income_label"]
    assert "参考" in module["steps"][-1]["label"]


def test_q4_and_annual_reports_use_their_own_qualification(client, db):
    from tests.factories import clear_qualification_facts, seed_qualification_fact
    account = db.query(models.Account).filter_by(code="test").one()
    clear_qualification_facts(db, account.id)
    seed_qualification_fact(db, account.id, quarter=4, verify_status="disqualified",
                            verify_note="第四季度核实不符合")
    seed_qualification_fact(db, account.id, caliber="annual", quarter=None)
    _move(db, date(2026, 11, 20),
          [("1122", "10000", "0"), ("6001", "0", "10000")], "第四季度收入")
    for period, expected in [({"quarter": 4}, "2500.00"), ({}, "500.00")]:
        report = client.get("/api/income-tax-report", params={"year": 2026, **period},
                            headers=HEADERS)
        assert report.status_code == 200, report.text
        assert Decimal(report.json()["tax_amount"]) == Decimal(expected)
        assert report.json()["small_micro_unconfirmed"] is False
    guide = client.get("/api/accounting-guide", params={"year": 2026, "quarter": 4},
                       headers=HEADERS)
    assert guide.status_code == 200, guide.text
    assert guide.json()["module_3_income_tax"]["tax_payable"] == 2500
    invalid = client.get("/api/income-tax-report", params={"year": 2026, "quarter": 5},
                         headers=HEADERS)
    assert invalid.status_code == 422


def _init_ledger(db, account_id):
    """给 API 新建的账套初始化总账（向导要求先建账，AP-7.3 不返回全 0）。"""
    from finance_integration import CHART_OF_ACCOUNTS
    acc = db.query(models.Account).filter(models.Account.id == account_id).one()
    ledger = models_finance.Ledger(
        code=acc.code, name=acc.name, type=acc.type or "company",
        taxpayer_type_l3=acc.taxpayer_type_l3 or "small_scale")
    db.add(ledger)
    db.flush()
    for code, name, atype in CHART_OF_ACCOUNTS:
        la = models_finance.LedgerAccount(
            ledger_id=ledger.id, code=code, name=name,
            account_type=atype, is_leaf=True, is_active=True)
        db.add(la)
        db.flush()
        db.add(models_finance.LedgerAccountBalance(
            ledger_account_id=la.id, balance_l4=0, debit_total_l4=0, credit_total_l4=0))
    db.commit()


def test_small_scale_over_headcount_guide_label_matches_module_3(client, db):
    """超 300 人的小规模：指南 profile 与 module_3 都判一般企业（25%）。

    季度用固定日期派生（不取 date.today()）：业务日期必须是可复现的常量，
    否则跨季首日跑会换属期、断言随之漂移。
    """
    suffix = date.today().strftime("%Y%m%d")  # 仅作 code 唯一性后缀
    created = client.post("/api/accounts", json={
        "type": "company", "urban_tax_rate_tier": "city",
        "name": "虚构超人数小规模", "code": f"gt-d10-guide-{suffix}",
        "taxpayer_type": "small_scale",
        "employee_count": 301, "total_assets": 1000000,
    }, headers=make_headers(operator="user"))
    assert created.status_code == 200, created.text
    account_id = created.json()["id"]
    _init_ledger(db, account_id)
    from tests.factories import seed_qualification_fact
    seed_qualification_fact(db, account_id, employee_count=301,
                            verify_status="disqualified", verify_note="人数超限")
    account_headers = make_headers(operator="user", account_id=str(account_id))
    ref_date = date(2026, 6, 30)
    quarter = (ref_date.month - 1) // 3 + 1

    guide = client.get("/api/accounting-guide", params={
        "year": ref_date.year, "quarter": quarter}, headers=account_headers)
    assert guide.status_code == 200, guide.text
    payload = guide.json()

    assert payload["profile"]["income_type"] == "general"
    assert payload["profile"]["income_label"] == "一般企业（25%）"
    assert payload["module_3_income_tax"]["entity_type"] == "general"
