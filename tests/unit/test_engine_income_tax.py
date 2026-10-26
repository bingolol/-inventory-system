"""IncomeTaxEngine 单元测试 — 只算不写（报告 C4 场景③）

覆盖:
  1. BR-15：亏损返回 tax_payable=0 / rate=0 / delta=0
  2. 小型微利盈利：600 × 25%×20% = 30.00，rate=0.25，delta=30
  3. 个体户（personal）：不计提企业所得税
"""
from datetime import datetime
from decimal import Decimal

import pytest

from models import Account
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from engine_income_tax import IncomeTaxEngine
from tests.factories import ensure_default_account


def post_manual_move(db, ledger_id, lines, move_date):
    move = AccountMove(ledger_id=ledger_id, move_type="test",
                       date_l1=move_date, state="posted")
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
    db.commit()
    return move


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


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
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("1000")),
            ("6601", Decimal("400"), Decimal("0")),
        ], datetime(2026, 5, 15))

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
