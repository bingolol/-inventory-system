"""#464 事务层：已月结月份拒绝补期初不留半笔记录；反月结审计与更正同事务落盘。"""
import pytest

from commands.base import dispatch
from commands.finance_commands import CreateOpeningBalance
from commands.month_end import ReopenPeriod
from engine_period_close import PeriodCloseEngine
from errors import BusinessError, ErrorCode
from models import OpeningBalance, OperationLog
from models_finance import AccountMove
from services.accounting_periods import is_period_closed

PERIOD = "2026-06"


def _opening_cmd(date):
    return CreateOpeningBalance(
        account_id=1, operator="user", date=date,
        cash_balance="0", bank_balance="500", accounts_receivable="0",
        inventory_value="0", fixed_assets_original="0",
        accumulated_depreciation="0", intangible_assets_original="0",
        accumulated_amortization="0", accounts_payable="0",
        tax_payable="0", long_term_borrowings="0",
        paid_in_capital="500", retained_earnings="0", force=True,
    )


def _counts(db):
    return (
        db.query(OpeningBalance).count(),
        db.query(AccountMove).filter(AccountMove.source_type == "opening_balance").count(),
        db.query(OperationLog).filter(OperationLog.operation == "create").count(),
    )


@pytest.mark.usefixtures("bootstrap_db")
class TestPeriodLockTransaction:
    def test_rejected_opening_balance_leaves_no_rows(self, db):
        PeriodCloseEngine(db).execute(1, PERIOD)
        db.commit()
        before = _counts(db)

        with pytest.raises(BusinessError) as caught:
            dispatch(_opening_cmd("2026-06-15"), db)

        assert caught.value.code == ErrorCode.PERIOD_CLOSED
        db.rollback()
        assert _counts(db) == before
        assert is_period_closed(db, 1, "2026-06-15") is True

    def test_reopen_audit_then_correction_then_reclose(self, db):
        PeriodCloseEngine(db).execute(1, PERIOD)
        db.commit()

        reopened = dispatch(ReopenPeriod(
            account_id=1, operator="user", period=PERIOD,
            reason="更正期初投入", ), db)
        assert reopened["closed"] is False
        log = db.query(OperationLog).filter(
            OperationLog.operation == "reopen",
            OperationLog.entity_type == "accounting_period",
        ).order_by(OperationLog.id.desc()).first()
        assert log is not None and "更正期初投入" in log.detail
        assert is_period_closed(db, 1, "2026-06-15") is False

        dispatch(_opening_cmd("2026-06-15"), db)
        assert db.query(OpeningBalance).count() == 1

        result = PeriodCloseEngine(db).execute(1, PERIOD)
        assert result["status"] == "ok"
        assert is_period_closed(db, 1, "2026-06-15") is True
