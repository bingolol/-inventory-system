"""税收滞纳金：第 24/29 行取数、来源分类、净额为零与冲红。"""
from datetime import date, datetime, time
from decimal import Decimal
from itertools import count

from factories import ensure_default_account
from finance_integration import post_journal, reverse_journal
from services.report_statements import read_income_statement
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


def _manual_move(db, lines, move_date=date(2026, 6, 26), source_type=None,
                 source_id=None, name="手工凭证"):
    from models_finance import Ledger
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type="manual",
                       date_l1=move_date, state="posted",
                       source_type=source_type, source_id=source_id)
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
        AccountMove.source_type == "personal_advance",
        AccountMove.source_id == pa.id,
        AccountMove.is_reversal == False,
    ).one()
    from models_finance import Ledger
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name=f"手工冲红-{original.name}",
                       move_type="manual", date_l1=move_date, state="posted",
                       source_type="personal_advance", source_id=pa.id,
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
    from crud.finance._snapshot import LedgerSnapshot
    from crud.finance.income_statement_credibility import income_statement_credibility
    from utils import end_of_day

    result = read_income_statement(db, 1, start, end)
    start_dt = datetime.strptime(start, "%Y-%m-%d")
    end_dt = end_of_day(datetime.strptime(end, "%Y-%m-%d"))
    snapshot = LedgerSnapshot(db, 1, bs_cutoff=end_dt,
                              period_start=start_dt, period_end=end_dt)
    result.update(income_statement_credibility(snapshot, result))
    result["non_operating_expense_other"] = (
        result["non_operating_expense"] - result["tax_late_fee"])
    for key in ("tax_late_fee", "non_operating_expense", "non_operating_expense_other"):
        result[key] = Decimal(str(result[key]))
    return result


def test_classified_tax_late_fee_feeds_income_statement(db):
    ensure_default_account(db)
    _advance(db)

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("3.98")
    assert result["tax_late_fee_unclassified"] == []
    assert result["non_operating_expense"] == Decimal("3.98")
    assert result["non_operating_expense_other"] == Decimal("0.00")


def test_personal_advance_without_business_nature_counts_but_stays_unclassified(db):
    """未填业务性质：票面 6701 金额照常进滞纳金，同时标未分类待核。

    原名字说「不当作滞纳金」，但正文断言 tax_late_fee == 3.98——
    金额确实进了滞纳金行（票面科目 6701 是事实），
    只是同时登记进 unclassified 提醒人工核对来源。
    名字已按实际行为改正：计数但不默认归类。
    """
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


def test_fixed_asset_disposal_is_other_not_late_fee(db):
    ensure_default_account(db)
    _manual_move(db, [("6701", "5.00", "0"), ("1601", "0", "5.00")],
                 move_date=date(2026, 6, 30), source_type="fixed_asset_disposal",
                 source_id=1, name="处置亏损")

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert result["tax_late_fee_unclassified"] == []
    assert result["non_operating_expense"] == Decimal("5.00")


def test_unknown_6701_source_keeps_line_29_unconfirmed(db):
    ensure_default_account(db)
    _manual_move(db, [("6701", "5.00", "0"), ("2241", "0", "5.00")],
                 move_date=date(2026, 6, 30), source_type=None, name="手工营业外支出")

    result = _is(db, "2026-01-01", "2026-09-30")

    assert result["tax_late_fee"] == Decimal("0.00")
    assert result["non_operating_expense_unclassified"]
