"""Explicit actual accounting-period setup for isolated direct-engine tests."""
from finance_integration import get_existing_ledger
from services.accounting_periods import ensure_open_period, get_period_row
from services.period_voucher_source import require_period_row
from workspace import get_test_run_id


def explicit_test_period_id(db, account_id, period):
    """Create only an isolated fixture's declared period; never reopen a closed one."""
    assert get_test_run_id(), "期间夹具只可用于隔离测试工作区"
    ledger = get_existing_ledger(db, account_id)
    assert ledger is not None, "期间夹具需要已核实真实总账归属"
    actual = get_period_row(db, ledger.id, period)
    if actual is None:
        actual = ensure_open_period(db, ledger.id, period)
    return require_period_row(db, ledger.id, actual.id, period).id
