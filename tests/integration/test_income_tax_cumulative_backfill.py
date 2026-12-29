"""GT-D12 复核整改：累计应纳回填必须按累计利润重算，且计划/写入可核对。

覆盖审查点：不能用「已预缴+特定业务预缴+应补」反推（GT-D11 前的应补是本季数），
回填结果必须等于 generate_income_tax_prepayment 的累计口径；计划生成后被改动
的行按 stale 跳过，不覆盖新值；每写一行留 operation_logs。
"""
from datetime import date
from decimal import Decimal

import models
import models_finance
from helpers import extract_data, make_headers
from migrations.income_tax_cumulative_actual import apply_backfill, plan_backfill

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


def _declare(client, period):
    resp = client.post("/api/tax/income-tax-declaration", json={
        "period": period, "special_business_prepaid": 0}, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return extract_data(resp.json())


class TestCumulativeBackfill:
    def test_recomputes_from_cumulative_profit_not_from_prepaid_plus_supplement(self, client, db):
        _profit(db, date(2026, 3, 20), "40000", "4000", "Q1")
        _declare(client, "2026-Q1")
        _profit(db, date(2026, 6, 20), "10000", "1000", "Q2")
        _declare(client, "2026-Q2")

        q1 = db.query(models_finance.IncomeTaxDeclaration).filter(
            models_finance.IncomeTaxDeclaration.period == "2026-Q1").one()
        q2 = db.query(models_finance.IncomeTaxDeclaration).filter(
            models_finance.IncomeTaxDeclaration.period == "2026-Q2").one()
        # 模拟历史行：Q1 未落库，Q2 被旧口径反推成本季数 450
        q1.cumulative_actual_tax_payable_l1 = None
        q2.cumulative_actual_tax_payable_l1 = Decimal("450.00")
        db.commit()

        plan = plan_backfill(db, 1)
        by_id = {item["id"]: item for item in plan}
        assert by_id[q1.id]["status"] == "fill"
        assert by_id[q1.id]["proposed"] == Decimal("1800.00")
        assert by_id[q2.id]["status"] == "diff"
        assert by_id[q2.id]["proposed"] == Decimal("2250.00")

        result = apply_backfill(db, plan)
        db.commit()
        assert result["changed"] == 2
        db.refresh(q1)
        db.refresh(q2)
        assert q1.cumulative_actual_tax_payable_l1 == Decimal("1800.00")
        assert q2.cumulative_actual_tax_payable_l1 == Decimal("2250.00")
        assert db.query(models.OperationLog).filter(
            models.OperationLog.entity_type == "income_tax_declaration").count() >= 2

        # 重复执行不变更
        again = apply_backfill(db, plan_backfill(db, 1))
        db.commit()
        assert again["changed"] == 0


class TestCumulativeBackfillStale:
    def test_stale_row_is_not_overwritten(self, client, db):
        _profit(db, date(2026, 3, 20), "40000", "4000", "Q1")
        _declare(client, "2026-Q1")
        row = db.query(models_finance.IncomeTaxDeclaration).filter(
            models_finance.IncomeTaxDeclaration.period == "2026-Q1").one()
        row.cumulative_actual_tax_payable_l1 = None
        db.commit()

        plan = plan_backfill(db, 1)
        # 计划生成后被人改过，写入时必须跳过
        row.cumulative_actual_tax_payable_l1 = Decimal("999.00")
        db.commit()

        result = apply_backfill(db, plan)
        db.commit()
        db.refresh(row)
        assert result["stale"] == 1
        assert row.cumulative_actual_tax_payable_l1 == Decimal("999.00")
