"""#464 期间锁：月结状态判据、无损益月结状态、反月结与重新月结。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
from commands.base import dispatch
from commands.month_end import ReopenPeriod
from test_support.period_source import explicit_test_period_id
from engine_period_close import PeriodCloseEngine
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountPeriod, Ledger
from operation_result import EntityType
from services.accounting_periods import is_period_closed, reopen_period
from tests.factories import ensure_default_account
from tests.unit.test_engine_period_close import net_balance, post_manual_move
from utils.period import period_hash

PERIOD = "2026-06"
ACCOUNT_ID = 1


db = command_fixtures.command_session


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    from test_support.command_session import signed_in
    with signed_in(db, 1):
        yield db.query(Ledger).filter(Ledger.code == "test").one()


def _period_row(db, ledger_id, period=PERIOD):
    return db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger_id,
        AccountPeriod.name == period,
    ).first()


def _seed_pnl(db, ledger):
    """6 月收入 1000 / 费用 400（净利润 600）。"""
    post_manual_move(db, ledger.id, [
        ("6001", Decimal("0"), Decimal("1000")),
        ("6601", Decimal("400"), Decimal("0")),
    ], datetime(2026, 6, 10))


def _reopen_cmd(**overrides):
    values = {"account_id": 1, "operator": "user", "period": PERIOD,
              "reason": "更正 6 月漏记销售退回"}
    values.update(overrides)
    return ReopenPeriod(**values)


class TestIsPeriodClosedReadsEffectiveMoves:
    def test_reversed_close_voucher_is_not_closed(self, db, ledger):
        original = AccountMove(
            ledger_id=ledger.id, move_type=EntityType.PERIOD_CLOSE.value,
            date_l1=date(2026, 6, 30), state="posted",
            source_type=EntityType.PERIOD_CLOSE.value,
            source_id=period_hash(PERIOD, EntityType.PERIOD_CLOSE.value),
            is_reversal=False,
        )
        db.add(original)
        db.flush()
        db.add(AccountMove(
            ledger_id=ledger.id, move_type=EntityType.REVERSE_ENTRY.value,
            date_l1=date(2026, 6, 30), state="posted",
            source_type=EntityType.REVERSE_ENTRY.value,
            is_reversal=True, reversed_entry_id=original.id,
        ))
        db.commit()

        assert is_period_closed(db, 1, date(2026, 6, 15)) is False

    def test_unreversed_close_voucher_is_closed(self, db, ledger):
        db.add(AccountMove(
            ledger_id=ledger.id, move_type=EntityType.PERIOD_CLOSE.value,
            date_l1=date(2026, 6, 30), state="posted",
            source_type=EntityType.PERIOD_CLOSE.value, is_reversal=False,
        ))
        db.commit()

        assert is_period_closed(db, 1, date(2026, 6, 15)) is True


class TestMonthCloseWithoutPnl:
    def test_close_marks_period_closed_without_zero_voucher(self, db, ledger):
        result = PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        assert result["status"] == "ok"
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
        ).count() == 0, "无损益月份不得制造零金额结转凭证"
        row = _period_row(db, ledger.id)
        assert row is not None and row.state == "closed"
        assert is_period_closed(db, 1, date(2026, 6, 15)) is True


class TestReopenPeriod:
    def test_reopen_reverses_close_and_restores_pnl(self, db, ledger):
        _seed_pnl(db, ledger)
        PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))
        original = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.is_reversal == False,
        ).one()

        result = dispatch(_reopen_cmd(), db)

        assert result["status"] == "reopened"
        assert result["period"] == PERIOD
        assert result["closed"] is False
        assert result["reversed_vouchers"] == [{
            "source_type": EntityType.PERIOD_CLOSE.value,
            "original_id": original.id,
            "reversal_id": result["reversed_vouchers"][0]["reversal_id"],
        }]
        reversal = db.get(AccountMove, result["reversed_vouchers"][0]["reversal_id"])
        assert reversal.is_reversal is True
        assert reversal.reversed_entry_id == original.id
        assert reversal.date_l1 == date(2026, 6, 30)
        # 损益余额恢复为结转前的发生额，4103 回到 0
        assert net_balance(db, ledger.id, "6001") == Decimal("-1000")
        assert net_balance(db, ledger.id, "6601") == Decimal("400")
        assert net_balance(db, ledger.id, "4103") == Decimal("0")
        assert _period_row(db, ledger.id).state == "open"
        assert is_period_closed(db, 1, date(2026, 6, 15)) is False

    def test_reopen_writes_audit_record_with_reason(self, db, ledger):
        _seed_pnl(db, ledger)
        PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        result = dispatch(_reopen_cmd(reason="更正 6 月漏记销售退回"), db)

        log = db.query(models.OperationLog).filter(
            models.OperationLog.account_id == ACCOUNT_ID,
            models.OperationLog.operation == "reopen",
            models.OperationLog.entity_type == "accounting_period",
        ).one()
        assert log.entity_id == result["account_period_id"]
        assert "2026-06" in log.detail
        assert "更正 6 月漏记销售退回" in log.detail
        assert log.business_source["period"] == PERIOD
        assert log.business_source["reason"] == "更正 6 月漏记销售退回"
        assert log.business_source["reversed_vouchers"] == result["reversed_vouchers"]
        assert log.operator == "user"

    def test_reopen_after_force_rerun_reverses_latest_close(self, db, ledger):
        _seed_pnl(db, ledger)
        engine = PeriodCloseEngine(db)
        engine.execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))
        source_period_id = explicit_test_period_id(db, 1, PERIOD)
        with pytest.raises(BusinessError) as rejected:
            engine.execute(1, PERIOD, force=True, account_period_id=source_period_id)
        assert rejected.value.code is ErrorCode.DATA_INTEGRITY_ERROR
        db.commit()
        reopened = dispatch(_reopen_cmd(), db)
        assert reopened["account_period_id"] == source_period_id
        engine.execute(1, PERIOD, account_period_id=source_period_id)
        effective = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.is_reversal == False,
        ).all()
        assert len(effective) == 2

        result = dispatch(_reopen_cmd(), db)

        assert [item["original_id"] for item in result["reversed_vouchers"]] == [effective[-1].id]
        assert is_period_closed(db, 1, date(2026, 6, 15)) is False
        assert net_balance(db, ledger.id, "4103") == Decimal("0")

    def test_reclose_after_reopen_works_without_force(self, db, ledger):
        _seed_pnl(db, ledger)
        engine = PeriodCloseEngine(db)
        engine.execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))
        dispatch(_reopen_cmd(), db)

        again = engine.execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))

        assert again["status"] == "ok"
        assert again["net_profit"] == 600.0
        assert _period_row(db, ledger.id).state == "closed"
        assert is_period_closed(db, 1, date(2026, 6, 15)) is True
        assert net_balance(db, ledger.id, "4103") == Decimal("-600")

    def test_reopen_requires_reason(self, db, ledger):
        _seed_pnl(db, ledger)
        PeriodCloseEngine(db).execute(1, PERIOD, account_period_id=explicit_test_period_id(db, 1, PERIOD))
        db.commit()

        with pytest.raises(BusinessError) as caught:
            dispatch(_reopen_cmd(reason="   "), db)

        assert caught.value.code == ErrorCode.REOPEN_REASON_REQUIRED
        assert is_period_closed(db, 1, date(2026, 6, 15)) is True

    def test_reopen_rejects_unclosed_period(self, db, ledger):
        with pytest.raises(BusinessError) as caught:
            dispatch(_reopen_cmd(), db)

        assert caught.value.code == ErrorCode.PERIOD_NOT_CLOSED
        assert "未月结" in str(caught.value)

    def test_reopen_rejects_invalid_period_format(self, db, ledger):
        with pytest.raises(BusinessError) as caught:
            dispatch(_reopen_cmd(period="2026-6"), db)

        assert caught.value.code == ErrorCode.VALIDATION_ERROR

    def test_reopen_service_rejects_missing_ledger(self, db):
        db.add(models.Account(
            id=1, name="未建账账本", code="no-ledger", type="company",
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city",
        ))
        db.commit()

        with pytest.raises(BusinessError) as caught:
            reopen_period(db, 1, PERIOD)

        assert caught.value.code == ErrorCode.LEDGER_NOT_INITIALIZED
