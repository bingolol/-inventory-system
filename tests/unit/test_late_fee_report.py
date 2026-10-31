"""税收滞纳金：第 24/29 行取数、来源分类、净额为零与冲红。"""
from datetime import date, datetime, time
from decimal import Decimal
from itertools import count

from factories import ensure_default_account
from finance_integration import post_journal, reverse_journal
from crud.finance.income_statement import generate_income_statement
import models
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

_SEQ = count(1)


def _ledger_account(db, code):
    return db.query(LedgerAccount).filter(LedgerAccount.code == code).one()


def _advance(db, amount="3.98", advance_date=date(2026, 6, 26),
             debit="6711", nature="tax_late_fee", description="Q1所得税滞纳金（缴款书TEST-001）"):
    pa = models.PersonalAdvance(
        account_id=1,
        advance_no=f"PA-T-{next(_SEQ)}",
        advancer_name="测试垫付人",
        amount_l1=Decimal(amount),
        advance_date_l1=datetime.combine(advance_date, time.min),
        debit_account_code=debit,
        settled_entity_type=nature,
        description=description,
        repayment_status="unpaid",
        paid_amount_l4=Decimal("0"),
        is_reversed=False,
    )
    db.add(pa)
    db.flush()
    post_journal(db, 1, "personal_advance", {
        "amount": Decimal(amount),
        "debit_account_code": debit,
        "date": advance_date.isoformat(),
        "partner_type": "advancer",
        "source_model": "personal_advance",
        "source_id": pa.id,
    })
    db.flush()
    return pa


def _manual_move(db, lines, move_date=date(2026, 6, 26), source_model=None,
                 source_id=None, name="手工凭证"):
    from models_finance import Ledger
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type="manual",
                       date_l1=move_date, state="posted",
                       source_model=source_model, source_id=source_id)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=_ledger_account(db, code).id,
            debit_l2=Decimal(debit), credit_l2=Decimal(credit),
        ))
    db.flush()
    return move


def _manual_reversal(db, pa, amount="3.98", move_date=date(2026, 7, 10), code="6711"):
    original = db.query(AccountMove).filter(
        AccountMove.source_model == "personal_advance",
        AccountMove.source_id == pa.id,
        AccountMove.is_reversal == False,
    ).one()
    from models_finance import Ledger
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name=f"手工冲红-{original.name}",
                       move_type="manual", date_l1=move_date, state="posted",
                       source_model="personal_advance", source_id=pa.id,
                       is_reversal=True, reversed_entry_id=original.id)
    db.add(move)
    db.flush()
    db.add(AccountMoveLine(
        move_id=move.id, ledger_account_id=_ledger_account(db, code).id,
        debit_l2=Decimal("0"), credit_l2=Decimal(amount),
    ))
    db.add(AccountMoveLine(
        move_id=move.id, ledger_account_id=_ledger_account(db, "2241").id,
        debit_l2=Decimal(amount), credit_l2=Decimal("0"),
    ))
    db.flush()
    return move


def _is(db, start, end):
    return generate_income_statement(db, 1, start, end)


def test_classified_tax_late_fee_feeds_income_statement(db):
    ensure_default_account(db)
    _advance(db)

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("3.98")
    assert result["tax_late_fee_unclassified"] == []
    assert result["non_operating_expense"] == Decimal("3.98")
    assert result["non_operating_expense_other"] == Decimal("0.00")


def test_personal_advance_without_business_nature_is_not_assumed_late_fee(db):
    ensure_default_account(db)
    _advance(db, nature=None, description="Q1所得税滞纳金（旧账摘要，未填业务性质）")

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("3.98")
    assert len(result["tax_late_fee_unclassified"]) == 1
    assert result["non_operating_expense_unclassified"]


def test_net_zero_still_checks_unclassified_sources(db):
    ensure_default_account(db)
    pa = _advance(db, nature=None, description="旧账未分类")
    reverse_journal(db, 1, "personal_advance", pa.id)

    result = _is(db, "2026-01-01", "2026-06-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert len(result["tax_late_fee_unclassified"]) == 2
    assert any(item["amount"] == "3.98" for item in result["tax_late_fee_unclassified"])
    assert any(item["amount"] == "-3.98" for item in result["tax_late_fee_unclassified"])


def test_classified_reversal_keeps_net_zero_without_pending(db):
    ensure_default_account(db)
    pa = _advance(db)
    reverse_journal(db, 1, "personal_advance", pa.id)

    result = _is(db, "2026-01-01", "2026-06-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert result["tax_late_fee_unclassified"] == []


def test_late_fee_reversal_in_later_period_makes_line_29_negative(db):
    ensure_default_account(db)
    pa = _advance(db)
    _manual_reversal(db, pa)

    result = _is(db, "2026-07-01", "2026-07-31")

    assert result["tax_late_fee"] == Decimal("-3.98")
    assert result["non_operating_expense"] == Decimal("-3.98")


def test_non_operating_expense_is_net_of_reversal_credit(db):
    ensure_default_account(db)
    pa = _advance(db)
    _manual_reversal(db, pa)

    result = _is(db, "2026-07-01", "2026-07-31")

    assert result["non_operating_expense"] == Decimal("-3.98")
    assert result["tax_late_fee"] == Decimal("-3.98")


def test_fixed_asset_disposal_is_other_not_late_fee(db):
    ensure_default_account(db)
    _manual_move(db, [("6701", "5.00", "0"), ("1601", "0", "5.00")],
                 move_date=date(2026, 6, 30), source_model="fixed_asset_disposal",
                 source_id=1, name="处置亏损")

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert result["tax_late_fee_unclassified"] == []
    assert result["non_operating_expense"] == Decimal("5.00")


def test_unknown_6701_source_keeps_line_29_unconfirmed(db):
    ensure_default_account(db)
    _manual_move(db, [("6701", "5.00", "0"), ("2241", "0", "5.00")],
                 move_date=date(2026, 6, 30), source_model=None, name="手工营业外支出")

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert result["non_operating_expense_unclassified"]
