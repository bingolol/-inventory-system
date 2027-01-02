"""Domain declarations, not central command-name branching, own approval evidence."""
from types import SimpleNamespace

import pytest

from commands.confirmation import ConfirmationDecl, confirmation_target_stamp


def test_stamp_callback_is_a_declared_optional_read_contract():
    db = object()
    calls = []

    def stamp(actual_db, actual_command):
        calls.append((actual_db, actual_command))
        return "exact-source"

    class Example:
        contract = SimpleNamespace(confirmation=ConfirmationDecl(summary="example", target_stamp=stamp))

    cmd = Example()
    assert confirmation_target_stamp(db, cmd) == "exact-source"
    assert calls == [(db, cmd)]

    class NoStamp:
        contract = SimpleNamespace(confirmation=ConfirmationDecl(summary="no source stamp"))

    assert confirmation_target_stamp(db, NoStamp()) is None
    assert calls == [(db, cmd)]
    with pytest.raises(RuntimeError, match="只读回调"):
        ConfirmationDecl(summary="invalid", target_stamp="guessed")


def test_existing_high_risk_commands_declare_exact_domain_readers():
    from commands.month_end import MonthEndClose, ReopenPeriod, _month_end_confirmation_stamp, _reopen_confirmation_stamp
    from commands.receivable_reconciliation_commands import (
        ApplyReceiptReconciliation, RevertReceiptReconciliation, actual_confirmation_stamp,
    )
    from commands.tax_payment_registration_commands import ConvertTaxPaymentRegistration, _registration_confirmation_stamp

    expected = {
        MonthEndClose: _month_end_confirmation_stamp, ReopenPeriod: _reopen_confirmation_stamp,
        ApplyReceiptReconciliation: actual_confirmation_stamp, RevertReceiptReconciliation: actual_confirmation_stamp,
        ConvertTaxPaymentRegistration: _registration_confirmation_stamp,
    }
    assert {cls: cls.contract.confirmation.target_stamp for cls in expected} == expected
    assert confirmation_target_stamp(object(), MonthEndClose(account_id=7, operator="user", period="2026-06")) is None
