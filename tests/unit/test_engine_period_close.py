"""PeriodCloseEngine 单元测试 — 期间损益结转（报告 C4 场景②）

覆盖:
  1. 结转后损益科目逐科目归零、差额进 4103
  2. 幂等：无 force 重跑 → skipped
  3. force 重跑不重复计提（4103 余额不翻倍）
  4. 12 月额外年结 4103→4104
  5. 4001 生产成本不在损益结转清单（ADR-0007：未完工项目成本滞留 BS 存货类）
"""
from datetime import datetime
from decimal import Decimal

import pytest

from account_codes import PRODUCTION_COST
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from engine_period_close import PeriodCloseEngine
from tests.factories import ensure_default_account


def post_manual_move(db, ledger_id, lines, move_date, move_type="test"):
    """直写一条已过账凭证作为期初损益数据（绕过 JournalEngine，仅用于布置场景）"""
    move = AccountMove(ledger_id=ledger_id, move_type=move_type,
                       date_l1=move_date, state="draft")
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


def net_balance(db, ledger_id, code, before=None):
    """科目（含子科目）借方合计 - 贷方合计"""
    q = db.query(
        LedgerAccount.code,
    ).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.like(f"{code}%"),
    )
    codes = [row.code for row in q.all()]
    total = Decimal("0")
    for c in codes:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == c).one()
        rows = db.query(AccountMoveLine).filter(
            AccountMoveLine.ledger_account_id == la.id).all()
        for ln in rows:
            total += (ln.debit_l2 or Decimal("0")) - (ln.credit_l2 or Decimal("0"))
    return total


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


class TestPeriodClose:
    def test_close_zeroes_pnl_and_books_net_profit(self, db, ledger):
        # 收入 1000 / 费用 400 → 净利润 600
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("1000")),
            ("6601", Decimal("400"), Decimal("0")),
        ], datetime(2026, 6, 10))

        result = PeriodCloseEngine(db).execute(1, "2026-06")

        assert result["status"] == "ok"
        assert result["net_profit"] == 600.0
        # 每个损益科目（含子科目口径）结平
        assert net_balance(db, ledger.id, "6001") == Decimal("0")
        assert net_balance(db, ledger.id, "6601") == Decimal("0")
        # 差额进 4103（贷方净额 600）
        assert net_balance(db, ledger.id, "4103") == Decimal("-600")

    def test_idempotent_skip_without_force(self, db, ledger):
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("500")),
        ], datetime(2026, 6, 10))
        engine = PeriodCloseEngine(db)
        first = engine.execute(1, "2026-06")
        assert first["status"] == "ok"
        second = engine.execute(1, "2026-06")
        assert second["status"] == "skipped"

    def test_force_rerun_does_not_double_book(self, db, ledger):
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("1000")),
            ("6601", Decimal("400"), Decimal("0")),
        ], datetime(2026, 6, 10))
        engine = PeriodCloseEngine(db)
        engine.execute(1, "2026-06")
        rerun = engine.execute(1, "2026-06", force=True)

        assert rerun["status"] == "ok"
        assert rerun["net_profit"] == 600.0
        # 冲红旧凭证 + 重结转后，4103 仍为 600 而非 1200
        assert net_balance(db, ledger.id, "4103") == Decimal("-600")

    def test_december_extra_year_close(self, db, ledger):
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("800")),
            ("6601", Decimal("300"), Decimal("0")),
        ], datetime(2026, 12, 5))
        result = PeriodCloseEngine(db).execute(1, "2026-12")

        assert result["status"] == "ok"
        assert result["year_close"]["status"] == "ok"
        assert result["year_close"]["transferred"] == 500.0
        # 年结后 4103 结平，4104 贷方净额 500
        assert net_balance(db, ledger.id, "4103") == Decimal("0")
        assert net_balance(db, ledger.id, "4104") == Decimal("-500")

    def test_production_cost_not_in_pnl_close_lists(self):
        """静态断言：4001 不在月结损益结转清单（防误结转，ADR-0007 边界）。"""
        assert PRODUCTION_COST not in PeriodCloseEngine.INCOME_CODES
        assert PRODUCTION_COST not in PeriodCloseEngine.EXPENSE_CODES

    def test_production_cost_balance_survives_period_close(self, db, ledger):
        """行为断言：4001 有余额时月结不动它，也不进净利润（BS 存货类列示）。"""
        post_manual_move(db, ledger.id, [
            (PRODUCTION_COST, Decimal("700"), Decimal("0")),  # 未完工项目成本
            ("6001", Decimal("0"), Decimal("300")),
        ], datetime(2026, 6, 10))

        result = PeriodCloseEngine(db).execute(1, "2026-06")

        assert result["status"] == "ok"
        assert result["net_profit"] == 300.0  # 4001 余额不计入当期损益
        assert net_balance(db, ledger.id, PRODUCTION_COST) == Decimal("700")
        assert net_balance(db, ledger.id, "4103") == Decimal("-300")
