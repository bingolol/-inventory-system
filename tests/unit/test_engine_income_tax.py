"""IncomeTaxEngine 单元测试 — 只算不写（报告 C4 场景③）

覆盖:
  1. BR-15：亏损返回 tax_payable=0 / rate=0 / delta=0
  2. 小型微利盈利：600 × 25%×20% = 30.00，rate=0.25，delta=30
  3. 个体户（personal）：不计提企业所得税
  4. #295：缴款借方不计入「已计提」，月结不把缴款再补提一遍
"""
from datetime import datetime
from decimal import Decimal

import pytest
from test_support.period_source import explicit_test_period_id

from models import Account
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from engine_income_tax import IncomeTaxEngine
from tests.factories import ensure_default_account


def post_manual_move(db, ledger_id, lines, move_date, source_type=None):
    move = AccountMove(ledger_id=ledger_id, move_type="test",
                       date_l1=move_date, state="draft", source_type=source_type)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id,
            LedgerAccount.code == code,
        ).one()
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=la.id,
            debit_l2=debit, credit_l2=credit,
            amount_residual_l2=debit or credit,
        ))
    db.flush()
    move.state = "posted"
    db.commit()
    return move


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


def _profit_move(db, ledger_id):
    """利润 600（收入 1000 − 费用 400）→ 小微目标应纳 30.00"""
    return post_manual_move(db, ledger_id, [
        ("6001", Decimal("0"), Decimal("1000")),
        ("6601", Decimal("400"), Decimal("0")),
    ], datetime(2026, 5, 15))


def _account_balances(db, ledger_id, code):
    la = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code).one()
    lines = db.query(AccountMoveLine).filter(
        AccountMoveLine.ledger_account_id == la.id).all()
    debit = sum((l.debit_l2 or Decimal("0")) for l in lines)
    credit = sum((l.credit_l2 or Decimal("0")) for l in lines)
    return debit, credit


class TestIncomeTaxEngine:
    def test_loss_returns_zero(self, db, ledger):
        """BR-15：亏损不计提"""
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("300")),
            ("6601", Decimal("500"), Decimal("0")),
        ], datetime(2026, 5, 15))

        r = IncomeTaxEngine(db).calculate(1, "2026-06")

        assert r.profit_l2 == Decimal("-200")
        assert r.tax_rate_l2 == Decimal("0")
        assert r.tax_payable_l2 == Decimal("0")
        assert r.delta_l2 == Decimal("0")
        assert r.trace["rate"]["final_type"] == "small_micro"

    def test_small_micro_profit(self, db, ledger):
        """利润 600 → 小微实际税负 5% → 应纳 30.00"""
        _profit_move(db, ledger.id)

        r = IncomeTaxEngine(db).calculate(1, "2026-06")

        assert r.profit_l2 == Decimal("600")
        assert r.tax_rate_l2 == Decimal("0.25")
        assert r.tax_payable_l2 == Decimal("30.00")
        assert r.delta_l2 == Decimal("30.00")
        assert r.trace["rate"]["final_type"] == "small_micro"

    def test_personal_income_type_skips_corporate_tax(self, db, ledger):
        """个体户缴个税，不计提企业所得税"""
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("1000")),
        ], datetime(2026, 5, 15))
        account = db.query(Account).filter(Account.code == ledger.code).one()
        account.type = "personal"
        db.commit()

        r = IncomeTaxEngine(db).calculate(1, "2026-06")

        assert r.tax_rate_l2 == Decimal("0")
        assert r.tax_payable_l2 == Decimal("0")
        assert r.trace["rate"]["income_type"] == "personal"


class TestPaymentDebitNotPosted:
    """#295：缴款借方是现金结算事实，不计入「已计提」、不被月结再补提一遍"""

    def test_payment_only_delta_targets_payable(self, db, ledger):
        """只缴款未计提：delta=目标应纳（不含缴款），不是 60"""
        _profit_move(db, ledger.id)
        post_manual_move(db, ledger.id, [
            ("222105", Decimal("30.00"), Decimal("0")),
            ("1002", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 10, 20), source_type="payment")

        r = IncomeTaxEngine(db).calculate(1, "2026-11")

        assert r.posted_l2 == Decimal("0")
        assert r.delta_l2 == Decimal("30.00")

    def test_accrued_then_paid_no_reaccrual(self, db, ledger):
        """已足额计提再缴款：delta=0，不产生新计提凭证"""
        _profit_move(db, ledger.id)
        post_manual_move(db, ledger.id, [
            ("6801", Decimal("30.00"), Decimal("0")),
            ("222105", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 9, 30), source_type="tax_income")
        post_manual_move(db, ledger.id, [
            ("222105", Decimal("30.00"), Decimal("0")),
            ("1002", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 10, 20), source_type="payment")

        r = IncomeTaxEngine(db).calculate(1, "2026-11")

        assert r.posted_l2 == Decimal("30.00")
        assert r.delta_l2 == Decimal("0")

    def test_payment_reversal_counts_back_as_posted(self, db, ledger):
        """红冲缴款与缴款同 source_type：一并排除，冲回后余额回到缴款前形状"""
        _profit_move(db, ledger.id)
        post_manual_move(db, ledger.id, [
            ("6801", Decimal("30.00"), Decimal("0")),
            ("222105", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 9, 30), source_type="tax_income")
        post_manual_move(db, ledger.id, [
            ("222105", Decimal("30.00"), Decimal("0")),
            ("1002", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 10, 20), source_type="payment")
        post_manual_move(db, ledger.id, [
            ("1002", Decimal("30.00"), Decimal("0")),
            ("222105", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 10, 21), source_type="payment")

        r = IncomeTaxEngine(db).calculate(1, "2026-11")

        assert r.posted_l2 == Decimal("30.00")
        assert r.delta_l2 == Decimal("0")

    def test_month_close_does_not_reaccrue_payment(self, db, ledger):
        """真实月结路径：缴款后月结计提 = 目标应纳，6801 不含缴款额，222105 净额归 0"""
        from engine_tax import TaxAccrualEngine

        _profit_move(db, ledger.id)
        post_manual_move(db, ledger.id, [
            ("222105", Decimal("30.00"), Decimal("0")),
            ("1002", Decimal("0"), Decimal("30.00")),
        ], datetime(2026, 10, 20), source_type="payment")

        result = TaxAccrualEngine(db).execute(1, "2026-11", is_prior_year=False, account_period_id=explicit_test_period_id(db, 1, "2026-11"))

        assert result["status"] == "ok"
        # 用 Decimal 比较，不用 float 等值：出现分位税额时浮点等值会脆
        # （execute 返回 float(curr_vat)，是既定实现，但断言侧应按金额口径比）
        assert Decimal(str(result["target_income_tax"])) == Decimal("30.00")
        assert Decimal(str(result["posted_income_tax"])) == Decimal("0.00")
        expense_debit, _expense_credit = _account_balances(db, ledger.id, "6801")
        assert expense_debit == Decimal("30.00")
        pay_debit, pay_credit = _account_balances(db, ledger.id, "222105")
        assert pay_debit == Decimal("30.00") and pay_credit == Decimal("30.00")
