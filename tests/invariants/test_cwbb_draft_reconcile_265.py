"""#265/#364 报送底稿单路径契约：DSL 取数、映射行次与可信度状态。"""
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from account_codes import (
    ACCOUNTS_RECEIVABLE,
    ADMINISTRATIVE_EXPENSES,
    BANK_DEPOSITS,
    FINANCIAL_EXPENSES,
    MAIN_BUSINESS_COST,
    MAIN_BUSINESS_INCOME,
    PAID_IN_CAPITAL,
    PROFIT_FOR_YEAR,
    RAW_MATERIALS,
    SHORT_TERM_LOANS,
    VAT_OUTPUT,
)
from errors import BusinessError, ErrorCode
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.definitions.income_statement import INCOME_STATEMENT

CAPITAL = Decimal("100000")
LOAN = Decimal("5000")
SALE_TOTAL = Decimal("11300")
SALE_INCOME = Decimal("10000")
SALE_VAT = Decimal("1300")
COGS = Decimal("6000")
ADMIN_EXP = Decimal("2000")
OPENING_RM = Decimal("3000")
BUSINESS_RM = Decimal("500")
CF_TX_AMOUNT = Decimal("88")
EXTRA_EXP = Decimal("800")


def _day(day):
    return date(2026, 6, day)


def _ledger_account_id(db, ledger_id, code):
    from models_finance import LedgerAccount
    return db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code == code,
    ).one()[0]


def _add_move(db, ledger_id, on_date, lines, *, source_type="sale", state="posted",
              name="MV", source_id=0):
    from models_finance import AccountMove, AccountMoveLine
    move = AccountMove(ledger_id=ledger_id, move_type="entry", date_l1=on_date,
                       source_type=source_type, source_id=source_id, name=name, state=state)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=_ledger_account_id(db, ledger_id, code),
            debit_l2=debit, credit_l2=credit, amount_residual_l2=debit or credit,
        ))
    db.flush()
    return move


@pytest.fixture
def ledger_id(db, bootstrap_db):
    from models import Account
    from models_finance import Ledger
    acc = db.query(Account).filter(Account.id == 1).one()
    return db.query(Ledger.id).filter(Ledger.code == acc.code).one()[0]


@pytest.fixture
def book(db, ledger_id):
    _add_move(db, ledger_id, _day(1), [
        (BANK_DEPOSITS, CAPITAL, Decimal("0")),
        (PAID_IN_CAPITAL, Decimal("0"), CAPITAL),
    ], source_type="opening", name="BASE-CAP")
    _add_move(db, ledger_id, _day(2), [
        (BANK_DEPOSITS, LOAN, Decimal("0")),
        (SHORT_TERM_LOANS, Decimal("0"), LOAN),
    ], source_type="loan", name="BASE-LOAN")
    _add_move(db, ledger_id, _day(10), [
        (ACCOUNTS_RECEIVABLE, SALE_TOTAL, Decimal("0")),
        (MAIN_BUSINESS_INCOME, Decimal("0"), SALE_INCOME),
        (VAT_OUTPUT, Decimal("0"), SALE_VAT),
    ], source_type="sale", name="BASE-SALE")
    _add_move(db, ledger_id, _day(12), [
        (MAIN_BUSINESS_COST, COGS, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), COGS),
    ], source_type="sale", name="BASE-COGS")
    _add_move(db, ledger_id, _day(15), [
        (ADMINISTRATIVE_EXPENSES, ADMIN_EXP, Decimal("0")),
        (BANK_DEPOSITS, Decimal("0"), ADMIN_EXP),
    ], source_type="expense", name="BASE-EXP")
    db.commit()
    return ledger_id


def _cwbb(db, report_type="monthly", report_date="2026-06-30"):
    from crud.finance import generate_cwbb_xqykjzz
    from models import Account
    account = db.query(Account).filter(Account.id == 1).one()
    return generate_cwbb_xqykjzz(db, 1, report_type, report_date, account)


def _row(report, statement, line_no):
    return next(row for row in report[statement] if row["line_no"] == line_no)


class TestCwbbLineMappingTables:
    def test_mapping_dsl_keys_exist_in_definitions(self):
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        definitions = (
            (CWBB_BALANCE_SHEET_LINES, {f.key for f in BALANCE_SHEET}),
            (CWBB_INCOME_STATEMENT_LINES, {f.key for f in INCOME_STATEMENT}),
            (CWBB_CASH_FLOW_LINES, {f.key for f in CASH_FLOW}),
        )
        for lines, keys in definitions:
            for line in lines:
                assert set(line.dsl_keys) <= keys, f"行 {line.line_no} 引用了不存在的 DSL 字段"
        for line in CWBB_INCOME_STATEMENT_LINES:
            assert not set(line.missing_dsl) & {f.key for f in INCOME_STATEMENT}

    def test_mapping_line_numbers_are_contiguous(self):
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        assert [l.line_no for l in CWBB_BALANCE_SHEET_LINES] == list(range(1, 54))
        assert [l.line_no for l in CWBB_INCOME_STATEMENT_LINES] == list(range(1, 33))
        assert [l.line_no for l in CWBB_CASH_FLOW_LINES] == list(range(1, 23))

    def test_draft_assembly_consumes_mapping_tables(self, db, book):
        from reports.cwbb_lines import (
            CWBB_BALANCE_SHEET_LINES,
            CWBB_CASH_FLOW_LINES,
            CWBB_INCOME_STATEMENT_LINES,
        )
        report = _cwbb(db)
        for statement, lines in (
            ("balance_sheet", CWBB_BALANCE_SHEET_LINES),
            ("income_statement", CWBB_INCOME_STATEMENT_LINES),
            ("cash_flow_statement", CWBB_CASH_FLOW_LINES),
        ):
            assert [(r["line_no"], r["name"]) for r in report[statement]] == [
                (line.line_no, line.name) for line in lines]


class TestDraftDslContract:
    def test_baseline_rows_amounts_and_statuses(self, db, book):
        report = _cwbb(db)
        assert (len(report["balance_sheet"]), len(report["income_statement"]),
                len(report["cash_flow_statement"])) == (53, 32, 22)
        assert _row(report, "balance_sheet", 1)["end_amount"] == 97000
        assert _row(report, "balance_sheet", 19)["end_amount"] == 0
        assert _row(report, "income_statement", 32)["period_amount"] == 2000
        assert _row(report, "income_statement", 15)["period_amount"] is None
        assert _row(report, "income_statement", 15)["period_status"] == "pending"
        assert _row(report, "income_statement", 5)["period_status"] == "not_applicable"
        assert _row(report, "cash_flow_statement", 3)["period_amount"] == 0
        assert "_reconciliation" not in report

    def test_annual_uses_cumulative_and_prior_amounts(self, db, book):
        report = _cwbb(db, "annual", "2026-12-31")
        assert _row(report, "income_statement", 32)["cumulative_amount"] == 2000
        assert _row(report, "income_statement", 32)["prior_amount"] == 0
        assert _row(report, "cash_flow_statement", 22)["prior_amount"] == 0

    def test_annual_balance_sheet_includes_prior_unclosed_profit(self, db, book, ledger_id):
        savepoint = db.begin_nested()
        _add_move(db, ledger_id, date(2025, 12, 15), [
            (ADMINISTRATIVE_EXPENSES, Decimal("70"), Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), Decimal("70")),
        ], source_type="expense", name="PRIOR-EXP")
        db.flush()

        report = _cwbb(db, "annual", "2026-12-31")
        assert _row(report, "balance_sheet", 51)["end_amount"] == 1930
        assert _row(report, "balance_sheet", 52)["end_amount"] == 101930
        assert _row(report, "balance_sheet", 53)["end_amount"] == 108230
        assert not any(issue["code"] == "balance_sheet_unbalanced"
                       for issue in report["precheck"]["issues"])
        savepoint.rollback()

    @pytest.mark.parametrize(
        "report_type, report_date, period_profit",
        [("quarterly", "2026-06-30", 2000), ("annual", "2026-12-31", 2000)],
    )
    def test_shared_year_window_preserves_closed_profit_and_equity(
        self, db, book, ledger_id, report_type, report_date, period_profit
    ):
        savepoint = db.begin_nested()
        _add_move(db, ledger_id, date(2026, 1, 10), [
            (ACCOUNTS_RECEIVABLE, SALE_INCOME, Decimal("0")),
            (MAIN_BUSINESS_INCOME, Decimal("0"), SALE_INCOME),
        ], source_type="sale", name="JAN-SALE")
        _add_move(db, ledger_id, date(2026, 1, 31), [
            (MAIN_BUSINESS_INCOME, SALE_INCOME, Decimal("0")),
            (PROFIT_FOR_YEAR, Decimal("0"), SALE_INCOME),
        ], source_type="period_close", name="JAN-CLOSE")
        db.flush()

        report = _cwbb(db, report_type, report_date)
        assert _row(report, "income_statement", 1)["cumulative_amount"] == 20000
        assert _row(report, "income_statement", 32)["cumulative_amount"] == 12000
        assert _row(report, "income_statement", 32)["period_amount"] == (
            period_profit if report_type == "quarterly" else 12000
        )
        assert _row(report, "balance_sheet", 51)["end_amount"] == 12000
        assert _row(report, "balance_sheet", 52)["end_amount"] == 112000
        assert _row(report, "balance_sheet", 53)["end_amount"] == 118300
        savepoint.rollback()

    def test_inventory_opening_exclusion_is_explicit_gap(self, db, book, ledger_id):
        savepoint = db.begin_nested()
        _add_move(db, ledger_id, date(2026, 1, 1), [
            (RAW_MATERIALS, OPENING_RM, Decimal("0")),
            (PAID_IN_CAPITAL, Decimal("0"), OPENING_RM),
        ], source_type="opening_balance", name="OPEN-RM")
        _add_move(db, ledger_id, _day(16), [
            (RAW_MATERIALS, BUSINESS_RM, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), BUSINESS_RM),
        ], source_type="purchase", name="BUY-RM")
        db.flush()
        report = _cwbb(db)
        assert _row(report, "balance_sheet", 10)["end_amount"] == 500
        assert _row(report, "balance_sheet", 10)["end_status"] == "pending"
        issue = next(i for i in report["precheck"]["issues"]
                     if i["code"] == "inventory_classification_missing")
        assert issue["amount"] == "3000.00"
        savepoint.rollback()

    def test_draft_pnl_invisible_and_posted_pnl_visible(self, db, book, ledger_id):
        draft = _add_move(db, ledger_id, _day(25), [
            (ADMINISTRATIVE_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="expense", state="draft", name="DRAFT-EXP")
        report = _cwbb(db)
        assert _row(report, "income_statement", 14)["period_amount"] == 2000

        savepoint = db.begin_nested()
        _add_move(db, ledger_id, _day(26), [
            (ADMINISTRATIVE_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="expense", state="posted", name="POSTED-EXP")
        db.flush()
        report = _cwbb(db)
        assert _row(report, "income_statement", 14)["period_amount"] == 2800
        assert _row(report, "income_statement", 32)["period_amount"] == 1200
        savepoint.rollback()

    def test_draft_bank_financial_voucher_invisible_in_direct_query(self, db, book, ledger_id):
        from models import BankAccount, BankTransaction
        bank = BankAccount(account_id=1, bank_name="虚构测试银行",
                           account_number="DRAFT-FIN", balance_l4=Decimal("0"))
        db.add(bank)
        db.flush()
        tx = BankTransaction(is_reversed=False, account_id=1, bank_account_id=bank.id,
                             transaction_type="outflow", amount_l1=EXTRA_EXP,
                             balance_after_l4=Decimal("0"),
                             transaction_date_l1=datetime(2026, 6, 25, 9),
                             description="虚构手续费", flow_category_l2="operating")
        db.add(tx)
        db.flush()
        _add_move(db, ledger_id, _day(25), [
            (FINANCIAL_EXPENSES, EXTRA_EXP, Decimal("0")),
            (BANK_DEPOSITS, Decimal("0"), EXTRA_EXP),
        ], source_type="bank_entry", source_id=tx.id, state="draft", name="DRAFT-FIN")
        from services.report_statements import read_income_statement
        result = read_income_statement(db, 1, "2026-06-01", "2026-06-30")
        assert result["interest_net_expense"] == 0.0

    def test_unconfirmed_cash_flow_excluded_and_pending(self, db, book, ledger_id):
        from models import CashFlowTransaction
        tx = CashFlowTransaction(account_id=1, type="outflow", amount_l1=CF_TX_AMOUNT,
                                 transaction_date_l1=datetime(2026, 6, 20, 12),
                                 description="缴纳税费", flow_category_l2="operating")
        db.add(tx)
        db.flush()
        report = _cwbb(db)
        for column in ("period", "cumulative"):
            row = _row(report, "cash_flow_statement", 5)
            assert row[column + "_amount"] is None
            assert row[column + "_status"] == "pending"
            assert _row(report, "cash_flow_statement", 20)[column + "_amount"] == 0
        issue = next(i for i in report["precheck"]["issues"]
                     if i["code"] == "cash_flow_classification_missing")
        assert issue["sources"] == [{"source_type": "cash_flow", "source_id": str(tx.id),
                                     "amount": str(CF_TX_AMOUNT)}]

        tx.cash_flow_item_code_l2 = "CF05"
        db.flush()
        report = _cwbb(db)
        assert _row(report, "cash_flow_statement", 5)["period_amount"] == 88
        assert _row(report, "cash_flow_statement", 20)["period_amount"] == -88
        assert _row(report, "cash_flow_statement", 5)["period_sources"] == [
            {"source_type": "cash_flow", "source_id": str(tx.id)}]

class TestDraftStructuralContract:
    def test_no_legacy_helpers_or_draft_reconcile_side(self):
        import inspect
        import crud.finance.cwbb_xqykjzz as module
        import reports.reconcile as reconcile
        source = inspect.getsource(module)
        assert "generate_income_statement" not in source
        assert "generate_cash_flow_statement" not in source
        assert "def _is_amount" not in source and "def _cf_amount" not in source
        assert not hasattr(reconcile, "reconcile_cwbb_draft")
        assert not hasattr(reconcile, "reconcile_draft_lines")

    @pytest.mark.parametrize("report_type, report_date, expected", [
        ("monthly", "2026-06-30", 6),
        ("quarterly", "2026-06-30", 6),
        ("annual", "2026-12-31", 4),
    ])
    def test_snapshot_construction_count(self, db, book, report_type, report_date, expected):
        import crud.finance.cwbb_xqykjzz as module
        import crud.finance._snapshot as snapshots
        import services.report_metrics as metrics
        # 底稿直接创建期间快照，期初快照由 opening_view 创建，两处共用同一计数。
        with patch.object(module, "LedgerSnapshot", wraps=module.LedgerSnapshot) as snapshot, \
                patch.object(snapshots, "LedgerSnapshot", snapshot), \
                patch.object(metrics, "LedgerSnapshot", wraps=metrics.LedgerSnapshot) as assets:
            _cwbb(db, report_type, report_date)
        assert snapshot.call_count == expected
        # 已结束季度的资产指标每季另读期初、期末各一次。
        assert assets.call_count == (8 if report_type == "annual" else 4)

    @pytest.fixture
    def client(self, db, book, monkeypatch):
        from main import app
        import database
        from database import get_db
        from sqlalchemy.orm import sessionmaker
        from test_support.auth import test_auth_headers
        from test_support.http_client import IsolatedTestClient
        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.get_bind()))
        app.dependency_overrides[get_db] = lambda: db
        test_auth_headers(account_id=1, db=db)
        with IsolatedTestClient(
                app, token_provider=lambda: test_auth_headers(account_id=1, db=db)) as c:
            c.headers.update({"X-Operator": "user", "X-Account-ID": "1"})
            yield c
        app.dependency_overrides.clear()

    def test_reconcile_sidecar_is_optional_and_does_not_change_report(self, client, db):
        from tests.integration.test_ledger_identity import _physical_snapshot

        url = "/api/financial-reports/cwbb-xqykjzz"
        params = {"report_type": "monthly", "date": "2026-06-30"}
        db.rollback()
        before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
        plain = client.get(url, params=params)
        assert plain.status_code == 200, plain.text
        assert "_reconciliation" not in plain.json()
        disabled = client.get(url, params={**params, "reconcile": "false"})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json() == plain.json()
        checked = client.get(url, params={**params, "reconcile": "true"})
        assert checked.status_code == 200, checked.text
        result = checked.json()
        sidecar = result.pop("_reconciliation")
        assert result == plain.json()  # 全部原底稿字段、金额、预检和指纹完全相同。
        assert set(sidecar) == {"balance_sheet", "income_statement", "cash_flow_statement"}
        assert set(sidecar["balance_sheet"]) == {"start", "end"}
        assert set(sidecar["income_statement"]) == {"period", "cumulative", "prior"}
        assert set(sidecar["cash_flow_statement"]) == {"period", "cumulative", "prior"}
        period = sidecar["income_statement"]["period"]
        assert period["report_type"] == "income_statement"
        assert period["independent_verified"] > 0
        revenue = next(row for row in period["fields"] if row["key"] == "revenue")
        assert revenue["identity"] == "independent" and revenue["matched"] is True
        assert revenue["engine_value"] == revenue["sql_value"] == float(SALE_INCOME)
        assert revenue["diff"] == 0.0
        db.rollback()
        assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before


class TestProfitMismatchGate:
    """#405 复审：利润表两路取数不一致必须抛 INCOME_STATEMENT_INVALID，不得静默出数。"""

    def test_profit_mismatch_error_carries_both_profits_and_diff(self, db, book, monkeypatch):
        import services.report_statements as statements_module
        monkeypatch.setattr(
            statements_module, "_ledger_independent_profit",
            lambda *args, **kwargs: Decimal("123.45"))
        with pytest.raises(BusinessError) as exc_info:
            statements_module.read_income_statement(db, 1, "2026-06-01", "2026-06-30")
        err = exc_info.value
        assert err.code == ErrorCode.INCOME_STATEMENT_INVALID
        assert Decimal(str(err.data["report_profit"])) == Decimal("2000")
        assert Decimal(str(err.data["ledger_independent_profit"])) == Decimal("123.45")
        assert Decimal(str(err.data["diff"])) == Decimal("1876.55")
        assert "快照利润总额" in err.message
        assert "总账独立直查利润总额" in err.message
        assert "未过账" in err.message and "未过账" in err.ai_instruction

    def test_matching_profit_passes_gate(self, db, book):
        import services.report_statements as statements_module
        result = statements_module.read_income_statement(db, 1, "2026-06-01", "2026-06-30")
        assert Decimal(str(result["gross_profit_total"])) == Decimal("2000")
