"""#71 跨年补提所得税 — 引擎 + 报表集成验证"""
from datetime import date
from decimal import Decimal

import pytest

from crud.finance.balance_sheet import generate_balance_sheet
from crud.finance.income_statement import generate_income_statement
from engine_tax import TaxAccrualEngine
from factories import ensure_default_account
from finance_integration import get_or_create_ledger_id, post_journal
from models_finance import AccountMoveLine, LedgerAccount


@pytest.fixture
def ledger_id(db):
    ensure_default_account(db, account_id=1)
    db.flush()
    post_journal(db, 1, "opening_balance", {
        "lines": [
            {"account_code": "1122", "debit": Decimal("10000"), "credit": Decimal("0")},
            {"account_code": "6001", "debit": Decimal("0"), "credit": Decimal("10000")},
        ],
        "date": date(2026, 5, 10),
        "source_model": "test_revenue",
        "source_id": 1,
    })
    db.flush()
    return get_or_create_ledger_id(db, 1)


def _code_net(db, ledger_id, code):
    rows = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def test_prior_year_accrual_keeps_reports_balanced(db, ledger_id):
    result = TaxAccrualEngine(db).execute(
        account_id=1, period="2026-05", is_prior_year=True
    )
    db.flush()

    assert result["is_prior_year"] is True
    assert _code_net(db, ledger_id, "6901") == (Decimal("500.00"), Decimal("500.00"))
    assert _code_net(db, ledger_id, "3004") == (Decimal("500.00"), Decimal("0.00"))

    bs = generate_balance_sheet(db, 1, "2026-12-31")
    is_report = generate_income_statement(db, 1, "2026-01-01", "2026-12-31")

    assert bs["balanced"] is True, bs
    assert Decimal(str(bs["diff"])) == Decimal("0.00")
    assert Decimal(str(bs["income_tax_liability"])) == Decimal("500.00")
    # 3004 借方余额 500 按 #397 落到具名去处并入流动资产合计，不再冲减权益
    assert Decimal(str(bs["retained_earnings"])) == Decimal("0.00")
    assert Decimal(str(bs["_retained_earnings_prev_debit"])) == Decimal("500.00")
    assert Decimal(str(bs["total_assets"])) == Decimal("10500.00")
    assert Decimal(str(bs["total_equity"])) == Decimal("10000.00")
    # 以前年度所得税不进当期利润表
    assert Decimal(str(is_report["income_tax_expense"])) == Decimal("0.00")
    assert Decimal(str(is_report["net_profit"])) == Decimal("10000.00")


def test_current_year_accrual_keeps_6801_and_reports_balanced(db, ledger_id):
    result = TaxAccrualEngine(db).execute(
        account_id=1, period="2026-05", is_prior_year=False
    )
    db.flush()

    assert result["is_prior_year"] is False
    assert _code_net(db, ledger_id, "6901") == (Decimal("0"), Decimal("0"))
    assert _code_net(db, ledger_id, "3004") == (Decimal("0"), Decimal("0"))
    assert _code_net(db, ledger_id, "6801") == (Decimal("500.00"), Decimal("0.00"))

    bs = generate_balance_sheet(db, 1, "2026-12-31")
    is_report = generate_income_statement(db, 1, "2026-01-01", "2026-12-31")

    assert bs["balanced"] is True, bs
    assert Decimal(str(bs["income_tax_liability"])) == Decimal("500.00")
    assert Decimal(str(is_report["income_tax_expense"])) == Decimal("500.00")
    assert Decimal(str(is_report["net_profit"])) == Decimal("9500.00")


def test_past_period_is_detected_as_prior_year_automatically(db, ledger_id):
    """2025 年期间在任何 2026 年之后的运行中都应自动判为以前年度。"""
    post_journal(db, 1, "opening_balance", {
        "lines": [
            {"account_code": "1122", "debit": Decimal("10000"), "credit": Decimal("0")},
            {"account_code": "6001", "debit": Decimal("0"), "credit": Decimal("10000")},
        ],
        "date": date(2025, 5, 10),
        "source_model": "test_revenue_2025",
        "source_id": 3,
    })
    db.flush()

    result = TaxAccrualEngine(db).execute(account_id=1, period="2025-05")
    db.flush()

    assert result["is_prior_year"] is True
    assert _code_net(db, ledger_id, "6901")[0] == Decimal("500.00")
