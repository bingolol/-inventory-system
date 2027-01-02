"""Pure, synthetic scope-comparison tests; integration still requires real transaction observers."""

from dataclasses import replace
from datetime import date

import pytest

from commands.impact_contract import (
    RowRef,
    ImpactKind,
    ImpactPlan,
    LedgerScope,
    ObservedWrite,
    Operation,
    ResultProof,
    WritePermit,
    WriteRole,
    check_actual_impact,
)

SCOPE = LedgerScope(
    11, "ledger-A", "work-A", "instance-A", "restore-1", "user-A", "session-A",
    lifecycle_revision=1, session_kind="browser", membership_generation="workspace_admin",
)
DAY = date(2026, 8, 4)
BANK = RowRef("bank_accounts", 9)
FLOW = RowRef("bank_transactions", 31)
MOVE = RowRef("account_moves", 41)


def _sample():
    plan = ImpactPlan(
        "CreateBankEntry",
        SCOPE,
        ImpactKind.POSTING,
        frozenset({DAY}),
        (
            WritePermit(
                "flow",
                "bank_transactions",
                Operation.INSERT,
                WriteRole.FACT,
                result_slot="flow",
                relation_refs=frozenset({BANK}),
                min_count=1,
                max_count=1,
            ),
            WritePermit(
                "balance",
                "bank_accounts",
                Operation.UPDATE,
                WriteRole.DERIVED,
                row_refs=frozenset({BANK}),
                relation_slots=("flow",),
                fields=frozenset({"balance_l4"}),
                min_count=1,
                max_count=1,
            ),
            WritePermit(
                "voucher",
                "account_moves",
                Operation.INSERT,
                WriteRole.FACT,
                result_slot="voucher",
                relation_slots=("flow",),
                min_count=1,
                max_count=1,
            ),
        ),
        frozenset({"flow", "voucher"}),
    )
    writes = (
        ObservedWrite(
            "bank_transactions",
            FLOW,
            Operation.INSERT,
            WriteRole.FACT,
            SCOPE,
            frozenset({DAY}),
            related=frozenset({BANK}),
        ),
        ObservedWrite(
            "bank_accounts",
            BANK,
            Operation.UPDATE,
            WriteRole.DERIVED,
            SCOPE,
            frozenset({DAY}),
            frozenset({"balance_l4"}),
            frozenset({FLOW}),
        ),
        ObservedWrite(
            "account_moves", MOVE, Operation.INSERT, WriteRole.FACT, SCOPE, frozenset({DAY}), related=frozenset({FLOW})
        ),
    )
    results = (ResultProof("flow", FLOW, SCOPE, True), ResultProof("voucher", MOVE, SCOPE, True))
    return plan, writes, results


@pytest.mark.parametrize("identity", [
    {"session_kind": None},
    {"membership_generation": None},
    {"session_kind": "mcp_device"},
])
def test_scope_rejects_missing_verified_session_authority(identity):
    from errors import BusinessError, ErrorCode
    with pytest.raises(BusinessError) as caught:
        replace(SCOPE, **identity)
    assert caught.value.code is ErrorCode.RULE_VIOLATION
    assert caught.value.data["contract_reason"] in (
        "missing real session kind or membership generation", "device must have its real parent authority")
    assert caught.value.data["details"]


def test_exact_effect_and_result():
    assert check_actual_impact(*_sample()) == ()


def test_mutation_unplanned_month_rejected():
    plan, writes, results = _sample()
    changed = replace(writes[2], fact_dates=frozenset({date(2026, 9, 4)}))
    errors = check_actual_impact(plan, (*writes[:2], changed), results)
    assert "UNPLANNED_ACTUAL_DATE" in {error.code for error in errors}


def test_mutation_wrong_account_and_owner_rejected():
    plan, writes, results = _sample()
    changed = replace(writes[1], scope=replace(SCOPE, account_id=12, ledger_uid="B"))
    errors = check_actual_impact(plan, (writes[0], changed, writes[2]), results)
    assert "WRONG_LEDGER_OR_IDENTITY" in {error.code for error in errors}


def test_mutation_wrong_same_account_bank_and_columns_rejected():
    plan, writes, results = _sample()
    changed = replace(writes[1], row=RowRef("bank_accounts", 99))
    assert "UNDECLARED_OR_AMBIGUOUS_EFFECT" in {
        error.code for error in check_actual_impact(plan, (writes[0], changed, writes[2]), results)
    }
    changed = replace(writes[1], changed_fields=frozenset({"balance_l4", "account_id"}))
    assert "UNDECLARED_OR_AMBIGUOUS_EFFECT" in {
        error.code for error in check_actual_impact(plan, (writes[0], changed, writes[2]), results)
    }


def test_mutation_wrong_voucher_source_and_doubled_write_rejected():
    plan, writes, results = _sample()
    changed = replace(writes[2], related=frozenset({RowRef("bank_transactions", 999)}))
    assert "UNDECLARED_OR_AMBIGUOUS_EFFECT" in {
        error.code for error in check_actual_impact(plan, (*writes[:2], changed), results)
    }
    assert "EFFECT_CARDINALITY" in {error.code for error in check_actual_impact(plan, (*writes, writes[0]), results)}


def test_mutation_missing_actual_or_receipt_rejected_and_replay_read_only():
    plan, writes, results = _sample()
    changed = replace(writes[0], complete=False)
    assert "UNOBSERVED_WRITE" in {error.code for error in check_actual_impact(plan, (changed, *writes[1:]), results)}
    assert "MISSING_RESULT_REFERENCE" in {error.code for error in check_actual_impact(plan, writes, results[:1])}
    assert "EFFECT_CARDINALITY" in {error.code for error in check_actual_impact(plan, (), results)}
    assert check_actual_impact(plan, (), results, replay=True) == ()
    assert "REPLAY_CHANGED_BUSINESS" in {
        error.code for error in check_actual_impact(plan, writes, results, replay=True)
    }


def test_physical_observation_shape_is_checked_before_business_adapters():
    from commands.impact_runtime import unverified_observation_violations

    valid = {"table": "payments", "row_id": 9, "operation": "insert", "before": {},
             "after": {"amount": "10.00"}, "changed_fields": frozenset({"amount"})}
    opaque = {**valid, "table": "business_pdf_originals", "row_id": "a" * 32}
    assert unverified_observation_violations([valid, {**valid, "operation": "update"},
                                             {**valid, "operation": "delete"}, opaque]) == ()
    for broken in (
        {"table": "payments", "operation": "unresolved_dml", "reason": "physical_count_mismatch"},
        {**valid, "row_id": None}, {**valid, "row_id": True}, {**valid, "table": ""},
        {**valid, "row_id": "a" * 32}, {**opaque, "row_id": 9}, {**opaque, "row_id": "A" * 32},
        {**valid, "after": None}, {k: v for k, v in valid.items() if k != "changed_fields"},
    ):
        errors = unverified_observation_violations([valid, broken])
        assert len(errors) == 1 and errors[0].code == "UNOBSERVED_WRITE"
        assert errors[0].table == broken["table"]
