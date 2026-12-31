"""#472 期初亏损：负数未分配利润可入账，读侧不再误报缺分录。

负值约定：输入侧只有 retained_earnings 允许为负（累计亏损）。
过账与报表读侧共用 opening_ledger_entries，按金额正负号判定借贷方向：
借类科目（OPENING_DEBITS）正数记借方、负数记贷方；
贷类科目（OPENING_CREDITS）正数记贷方、负数记借方——亏损时记借方 4104。
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_support import command_session as command_fixtures

import models
from commands.base import dispatch
from commands.finance_commands import CreateOpeningBalance
from crud.finance.opening_balances import opening_ledger_entries
from errors import BusinessError, ErrorCode
from finance_integration import EXPENSE_ACCOUNT_CODE_MAP  # noqa: F401 保证图表初始化同一入口
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from services.report_statements import read_balance_sheet
from tests.factories import ensure_default_account


db = command_fixtures.signed_db


def _ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


def _account_id(db):
    return db.query(models.Account).filter(models.Account.code == "test").one().id


def _la(db, code):
    return db.query(LedgerAccount).join(
        Ledger, LedgerAccount.ledger_id == Ledger.id,
    ).filter(Ledger.code == "test", LedgerAccount.code == code).one()


def _move(db, lines, move_date=date(2026, 1, 1), source_type=None, source_id=None):
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name="期初凭证", move_type="manual",
                       date_l1=move_date, state="posted",
                       source_type=source_type, source_id=source_id)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, code).id,
                               debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _move_lines(db, source_id):
    db.expire_all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in db.query(
            LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
        ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .join(AccountMove, AccountMove.id == AccountMoveLine.move_id)
        .filter(AccountMove.source_type == EntityType.OPENING_BALANCE.value,
                AccountMove.source_id == source_id)
        .all()
    }


def _manual_opening(db, **fields):
    _ledger(db)
    opening = models.OpeningBalance(
        account_id=_account_id(db), date_l1=date(2026, 1, 1), **fields)
    db.add(opening)
    db.flush()
    return opening


class TestOpeningLedgerEntries:
    """方向派生：正数按科目常态方向，负数反向，零/空跳过。"""

    def test_loss_opening_puts_negative_retained_earnings_on_debit_side(self):
        entries = opening_ledger_entries(SimpleNamespace(
            bank_balance=Decimal("90"),
            paid_in_capital=Decimal("100"),
            retained_earnings=Decimal("-10"),
        ))
        assert entries == [
            {"account_code": "1002", "field": "bank_balance",
             "side": "debit", "amount": Decimal("90")},
            {"account_code": "3001", "field": "paid_in_capital",
             "side": "credit", "amount": Decimal("100")},
            {"account_code": "4104", "field": "retained_earnings",
             "side": "debit", "amount": Decimal("10")},
        ]

    def test_positive_retained_earnings_stays_on_credit_side(self):
        entries = opening_ledger_entries(SimpleNamespace(
            bank_balance=Decimal("110"),
            paid_in_capital=Decimal("100"),
            retained_earnings=Decimal("10"),
        ))
        assert {"account_code": "4104", "field": "retained_earnings",
                "side": "credit", "amount": Decimal("10")} in entries

    def test_zero_and_absent_fields_are_skipped(self):
        entries = opening_ledger_entries(SimpleNamespace(
            bank_balance=Decimal("100"),
            retained_earnings=Decimal("0"),
            paid_in_capital=None,
        ))
        assert entries == [
            {"account_code": "1002", "field": "bank_balance",
             "side": "debit", "amount": Decimal("100")},
        ]


class TestLossOpeningPostsAndReads:
    def test_loss_opening_posts_balanced_lines_and_report_shows_loss(self, db):
        """银行 90、实收资本 100、未分配利润 −10：入账、凭证方向、报表与读侧全通。"""
        _ledger(db)
        aid = _account_id(db)
        opening = dispatch(CreateOpeningBalance(
            account_id=aid, operator="user", date="2026-01-01",
            bank_balance=Decimal("90"), paid_in_capital=Decimal("100"),
            retained_earnings=Decimal("-10"),
        ), db)
        assert Decimal(str(opening.retained_earnings_l1)) == Decimal("-10")

        assert _move_lines(db, opening.id) == {
            "1002": (Decimal("90"), Decimal("0")),
            "3001": (Decimal("0"), Decimal("100")),
            "4104": (Decimal("10"), Decimal("0")),
        }

        sheet = read_balance_sheet(db, aid, "2026-09-30")
        assert sheet["retained_earnings"] == -10
        assert sheet["total_equity"] == 90
        assert sheet["total_assets"] == 90
        assert sheet["balanced"] is True

    def test_read_side_recognizes_manual_debit_4104_line(self, db):
        """内存账本直接构造匹配的借方 4104 分录：读侧不得再误报缺分录。"""
        opening = _manual_opening(
            db, bank_balance_l1=Decimal("90"), paid_in_capital_l1=Decimal("100"),
            retained_earnings_l1=Decimal("-10"))
        _move(db, [("1002", Decimal("90"), Decimal("0")),
                   ("4104", Decimal("10"), Decimal("0")),
                   ("3001", Decimal("0"), Decimal("100"))],
              move_date=opening.date_l1, source_type=EntityType.OPENING_BALANCE.value,
              source_id=opening.id)
        sheet = read_balance_sheet(db, opening.account_id, "2026-09-30")
        assert sheet["retained_earnings"] == -10
        assert sheet["balanced"] is True

    def test_read_side_rejects_negative_opening_posted_on_wrong_side(self, db):
        """负值期初必须记在借方；记成贷方仍按缺分录拦截，方向判定不能被放宽成「有行就算」。"""
        opening = _manual_opening(
            db, bank_balance_l1=Decimal("90"), paid_in_capital_l1=Decimal("100"),
            retained_earnings_l1=Decimal("-10"))
        _move(db, [("1002", Decimal("90"), Decimal("0")),
                   ("4104", Decimal("0"), Decimal("10")),
                   ("3001", Decimal("0"), Decimal("100"))],
              move_date=opening.date_l1, source_type=EntityType.OPENING_BALANCE.value,
              source_id=opening.id)
        with pytest.raises(BusinessError) as exc:
            read_balance_sheet(db, opening.account_id, "2026-09-30")
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert "利润分配（4104）" in str(exc.value)
