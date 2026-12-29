"""GT-D11：跨季企业所得税应补必须两端同为累计口径。

A200000 第32行 = 累计实际应纳 − 本年累计已预缴。修复前用「本季实际应纳」
减「累计已预缴」（450 − 1800 = −1350）。官方申报按原表事实录入（本年累计
金额列），公式核验只看官方字段；系统测算的累计口径在 system_estimate 并列
对照。复验判据：

- Q1：累计应纳 1800 / 已预缴 0 / 应补 1800
- Q2：累计应纳 2250 / 已预缴 1800 / 应补 450
- Q3：累计应纳 2700 / 已预缴 2250 / 应补 450；
  利润不再增长时应补 0，不得为负、不得重复补缴。
"""
from datetime import date
from decimal import Decimal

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


def _profit(db, day, revenue, cost, name):
    _move(db, day, [("1122", revenue, "0"), ("6001", "0", revenue)], f"{name}-收入")
    _move(db, day, [("6401", cost, "0"), ("1405", "0", cost)], f"{name}-成本")


def _declare(client, period, actual, prepaid, supplement):
    """按官方原表事实申报：金额列为本年累计口径，第32行=累计实际应纳−累计已预缴。"""
    resp = client.post("/api/tax/income-tax-declaration", json={
        "period": period, "special_business_prepaid": 0,
        "actual_tax_payable": actual,
        "declared_prepaid_cumulative": prepaid,
        "tax_supplement": supplement,
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return extract_data(resp.json())


def _amount(row, field):
    return Decimal(str(row[field]))


def _q1_q2(client, db):
    """Q1 利润 36000、Q2 本季利润 9000，并各自按官方事实完成申报。"""
    _profit(db, date(2026, 3, 20), "40000", "4000", "Q1")
    q1 = _declare(client, "2026-Q1", "1800.00", "0", "1800.00")
    assert _amount(q1["declaration"], "actual_profit_l1") == Decimal("36000.00")
    assert _amount(q1["declaration"], "actual_tax_payable_l1") == Decimal("1800.00")
    assert _amount(q1["declaration"], "cumulative_actual_tax_payable_l1") == Decimal("1800.00")
    assert _amount(q1["declaration"], "declared_prepaid_cumulative_l1") == Decimal("0")
    assert _amount(q1["declaration"], "tax_supplement_l1") == Decimal("1800.00")
    assert _amount(q1["system_estimate"], "cumulative_actual_tax_payable") == Decimal("1800.00")
    assert q1["official_fact_check"]["formula_verified"] is True

    _profit(db, date(2026, 6, 20), "10000", "1000", "Q2")
    q2 = _declare(client, "2026-Q2", "2250.00", "1800.00", "450.00")
    assert _amount(q2["declaration"], "actual_profit_l1") == Decimal("9000.00")
    assert _amount(q2["system_estimate"], "cumulative_actual_tax_payable") == Decimal("2250.00")
    assert _amount(q2["declaration"], "cumulative_actual_tax_payable_l1") == Decimal("2250.00")
    assert _amount(q2["declaration"], "declared_prepaid_cumulative_l1") == Decimal("1800.00")
    assert _amount(q2["declaration"], "tax_supplement_l1") == Decimal("450.00")
    return q2


class TestSupplementWithinSameCumulativeProfit:
    def test_q3_flat_profit_yields_zero_not_negative(self, client, db):
        _q1_q2(client, db)

        # Q3 无新增利润：累计应纳仍 2250，累计已预缴 2250 → 应补 0
        q3 = _declare(client, "2026-Q3", "2250.00", "2250.00", "0")
        assert _amount(q3["system_estimate"], "cumulative_actual_tax_payable") == Decimal("2250.00")
        assert _amount(q3["declaration"], "declared_prepaid_cumulative_l1") == Decimal("2250.00")
        assert _amount(q3["declaration"], "tax_supplement_l1") == Decimal("0.00")


class TestSupplementGrowsWithQuarterProfit:
    def test_q3_pays_only_the_increment(self, client, db):
        _q1_q2(client, db)

        _profit(db, date(2026, 9, 20), "10000", "1000", "Q3")
        q3 = _declare(client, "2026-Q3", "2700.00", "2250.00", "450.00")
        assert _amount(q3["declaration"], "actual_profit_l1") == Decimal("9000.00")
        assert _amount(q3["system_estimate"], "cumulative_actual_tax_payable") == Decimal("2700.00")
        assert _amount(q3["declaration"], "declared_prepaid_cumulative_l1") == Decimal("2250.00")
        assert _amount(q3["declaration"], "tax_supplement_l1") == Decimal("450.00")
