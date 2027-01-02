"""#71 跨年补提所得税 — 6901 以前年度损益调整

当年月结仍走 6801；以前年度（业务年度早于当前会计年度）走
借 6901 / 贷 222105，并同笔结转 借 3004 / 贷 6901。
"""
from datetime import date
from decimal import Decimal

import pytest

from accounting_engine import is_prior_year_period
from test_support.period_source import explicit_test_period_id
from engine_tax import TaxAccrualEngine
from finance_integration import CHART_OF_ACCOUNTS, post_journal
from models import Account
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import ensure_identity_baseline, seed_qualification_fact


@pytest.fixture
def small_scale_account(db):
    a = Account(id=1, name="小规模测试", type="company", code="py-test",
                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    # P0-2 接线：资格按属期事实判定（用例属期 2026-05 → 预缴 Q2 口径），
    # 种已核实符合的合法事实，让本文件专注跨年补提口径本身。
    seed_qualification_fact(db, a.id, caliber="prepayment", year=2026, quarter=2,
                            employee_count=10)
    db.commit()
    return a


@pytest.fixture
def ledger(db, small_scale_account):
    item = Ledger(id=1, account_uid=small_scale_account.ledger_uid, name="小规模账本", type="company", code="py-test",
                  taxpayer_type_l3="small_scale")
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def full_accts(db, ledger):
    result = {}
    for code, name, atype in CHART_OF_ACCOUNTS:
        la = LedgerAccount(ledger_id=ledger.id, code=code, name=name,
                           account_type=atype, is_leaf=True)
        db.add(la)
        db.flush()
        result[code] = la
    db.commit()
    return result


def _post_revenue(db, amount: Decimal, move_date: date = date(2026, 5, 10)):
    """过一张只有收入的最小凭证，用于构造利润。"""
    return post_journal(db, 1, "opening_balance", {
        "lines": [
            {"account_code": "1122", "debit": amount, "credit": Decimal("0")},
            {"account_code": "6001", "debit": Decimal("0"), "credit": amount},
        ],
        "date": move_date,
        "source_model": "test_revenue",
        "source_id": 1,
    })


def _net(db, ledger, code):
    """返回 (借方合计, 贷方合计)。"""
    rows = db.query(
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code == code,
    ).all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def _move_types(db, ledger):
    return [m.move_type for m in db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger.id).all()]


class TestPriorYearPeriodDetection:
    def test_earlier_year_is_prior_year(self):
        assert is_prior_year_period(date(2025, 12, 1), as_of=date(2026, 1, 15)) is True

    def test_same_year_is_not_prior_year(self):
        assert is_prior_year_period(date(2026, 1, 1), as_of=date(2026, 12, 31)) is False

    def test_future_year_is_not_prior_year(self):
        assert is_prior_year_period(date(2027, 1, 1), as_of=date(2026, 6, 1)) is False


class TestPriorYearIncomeTaxAccrual:
    def test_prior_year_accrual_uses_6901_and_closes_to_3004(
        self, db, small_scale_account, ledger, full_accts
    ):
        """跨年补提：6901 结平，3004 借方承担调整，6801 不动。"""
        _post_revenue(db, Decimal("10000"))

        result = TaxAccrualEngine(db).execute(
            account_id=1, period="2026-05", is_prior_year=True,
            account_period_id=explicit_test_period_id(db, 1, "2026-05"),
        )
        db.flush()

        assert result["status"] == "ok"
        assert result["is_prior_year"] is True
        assert Decimal(str(result["target_income_tax"])) == Decimal("500.00")

        d6901, c6901 = _net(db, ledger, "6901")
        assert d6901 == Decimal("500.00")
        assert c6901 == Decimal("500.00")

        d3004, c3004 = _net(db, ledger, "3004")
        assert d3004 == Decimal("500.00")
        assert c3004 == Decimal("0.00")

        d6801, c6801 = _net(db, ledger, "6801")
        assert (d6801, c6801) == (Decimal("0"), Decimal("0"))

        d222105, c222105 = _net(db, ledger, "222105")
        assert (d222105, c222105) == (Decimal("0"), Decimal("500.00"))

        types = _move_types(db, ledger)
        assert "tax_income_prior_year" in types
        assert "tax_income_prior_year_close" in types
        assert "tax_income" not in types

    def test_prior_year_repeat_close_posts_supplement_difference(
        self, db, small_scale_account, ledger, full_accts
    ):
        """同一属期利润增加后重跑，应补提差额而不是静默跳过。"""
        _post_revenue(db, Decimal("10000"))
        engine = TaxAccrualEngine(db)
        engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        post_journal(db, 1, "opening_balance", {
            "lines": [
                {"account_code": "1122", "debit": Decimal("10000"), "credit": Decimal("0")},
                {"account_code": "6001", "debit": Decimal("0"), "credit": Decimal("10000")},
            ],
            "date": date(2026, 5, 20),
            "source_model": "test_revenue_more",
            "source_id": 4,
        })
        db.flush()

        result = engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        assert Decimal(str(result["target_income_tax"])) == Decimal("1000.00")
        assert _net(db, ledger, "6901") == (Decimal("1000.00"), Decimal("1000.00"))
        assert _net(db, ledger, "3004") == (Decimal("1000.00"), Decimal("0.00"))
        assert _net(db, ledger, "222105") == (Decimal("0"), Decimal("1000.00"))

    def test_current_year_accrual_keeps_6801(
        self, db, small_scale_account, ledger, full_accts
    ):
        """当年月结行为不变：仍走 6801，不产生 6901/3004 分录。"""
        _post_revenue(db, Decimal("10000"))

        result = TaxAccrualEngine(db).execute(
            account_id=1, period="2026-05", is_prior_year=False,
            account_period_id=explicit_test_period_id(db, 1, "2026-05"),
        )
        db.flush()

        assert result["is_prior_year"] is False
        d6801, c6801 = _net(db, ledger, "6801")
        assert d6801 == Decimal("500.00")
        assert c6801 == Decimal("0.00")

        assert _net(db, ledger, "6901") == (Decimal("0"), Decimal("0"))
        assert _net(db, ledger, "3004") == (Decimal("0"), Decimal("0"))

        types = _move_types(db, ledger)
        assert "tax_income" in types
        assert "tax_income_prior_year" not in types

    def test_prior_year_reversal_swaps_direction_and_closes_to_3004(
        self, db, small_scale_account, ledger, full_accts
    ):
        """跨年冲回：借 222105 贷 6901，再借 6901 贷 3004，6901 仍结平。"""
        _post_revenue(db, Decimal("10000"))
        engine = TaxAccrualEngine(db)
        engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        # 利润下降 → 目标税额为 0 → 冲回已计提的 500
        post_journal(db, 1, "opening_balance", {
            "lines": [
                {"account_code": "6001", "debit": Decimal("10000"), "credit": Decimal("0")},
                {"account_code": "1122", "debit": Decimal("0"), "credit": Decimal("10000")},
            ],
            "date": date(2026, 5, 20),
            "source_model": "test_revenue_down",
            "source_id": 2,
        })
        db.flush()

        result = engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        assert Decimal(str(result["target_income_tax"])) == Decimal("0.00")
        d6901, c6901 = _net(db, ledger, "6901")
        assert d6901 == Decimal("1000.00")
        assert c6901 == Decimal("1000.00")

        d3004, c3004 = _net(db, ledger, "3004")
        assert d3004 == Decimal("500.00")
        assert c3004 == Decimal("500.00")

        d222105, c222105 = _net(db, ledger, "222105")
        assert (d222105, c222105) == (Decimal("500.00"), Decimal("500.00"))

        types = _move_types(db, ledger)
        assert "tax_income_prior_year_reversal" in types
        assert "tax_income_prior_year_close_reversal" in types

    def test_reaccrual_after_reversal_creates_new_voucher(
        self, db, small_scale_account, ledger, full_accts
    ):
        """冲回后利润恢复，同一差额再次补提必须生成新凭证，不能命中已冲红旧凭证。"""
        _post_revenue(db, Decimal("10000"))
        engine = TaxAccrualEngine(db)
        engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        post_journal(db, 1, "opening_balance", {
            "lines": [
                {"account_code": "6001", "debit": Decimal("10000"), "credit": Decimal("0")},
                {"account_code": "1122", "debit": Decimal("0"), "credit": Decimal("10000")},
            ],
            "date": date(2026, 5, 20), "source_model": "test_revenue_down", "source_id": 2,
        })
        db.flush()
        engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        post_journal(db, 1, "opening_balance", {
            "lines": [
                {"account_code": "1122", "debit": Decimal("10000"), "credit": Decimal("0")},
                {"account_code": "6001", "debit": Decimal("0"), "credit": Decimal("10000")},
            ],
            "date": date(2026, 5, 25), "source_model": "test_revenue_again", "source_id": 5,
        })
        db.flush()
        result = engine.execute(account_id=1, period="2026-05", is_prior_year=True, account_period_id=explicit_test_period_id(db, 1, "2026-05"))
        db.flush()

        assert Decimal(str(result["target_income_tax"])) == Decimal("500.00")
        d222105, c222105 = _net(db, ledger, "222105")
        assert c222105 - d222105 == Decimal("500.00")
        d6901, c6901 = _net(db, ledger, "6901")
        assert d6901 == c6901
        assert _move_types(db, ledger).count("tax_income_prior_year") == 2


class TestPriorYearChartAccounts:
    def test_chart_contains_prior_year_accounts(self):
        codes = [c[0] for c in CHART_OF_ACCOUNTS]
        assert "6901" in codes
        assert "3004" in codes
