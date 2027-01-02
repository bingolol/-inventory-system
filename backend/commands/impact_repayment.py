"""Confirmed original-bank repayment impact: no second cash event."""
from enums import AccountMoveState
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_journal import journal_layout_permits, journal_day as _day, observe_journal_posting
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.repayment_facts import resolve_unallocated_bank_source


def _resolve_unallocated(cmd, db, scope: LedgerScope):
    tx, existing = resolve_unallocated_bank_source(db, cmd.account_id, cmd.data.bank_transaction_id)
    day = _day(tx.transaction_date_l1)
    permits = []
    prior = ()
    if existing is not None:
        from models_finance import AccountMove
        moves = db.query(AccountMove).filter_by(
            ledger_id=scope.gl_ledger_id, source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
            source_id=existing.id, state=AccountMoveState.POSTED, is_reversal=False,
        ).all()
        if len(moves) != 1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "偿还原次凭证无法唯一核实"})
        prior = (("repayment", RowRef("personal_advance_repayments", existing.id)),
                 ("voucher", RowRef("account_moves", moves[0].id)))
    else:
        permits.append(WritePermit(
            "repayment", "personal_advance_repayments", Operation.INSERT, WriteRole.FACT,
            result_slot="repayment", relation_refs=frozenset({RowRef("bank_transactions", tx.id),
                                                           RowRef("bank_accounts", tx.bank_account_id)}),
            expected_attrs=(("advance_id", None), ("allocation_status", "pending"), ("is_reversed", False)),
            min_count=1, max_count=1,
        ))
        permits.extend(journal_layout_permits(
            db, scope, day, financial_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,
            source_type=EntityType.PERSONAL_ADVANCE_REPAY.value, source_slot="repayment",
            source_payload={"amount": tx.amount_l1, "bank_account_id": tx.bank_account_id,
                            "partner_id": None, "partner_type": "advancer"},
        ))
        permits.append(WritePermit(
            "audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("repayment",),
            expected_attrs=(("entity_type", EntityType.PERSONAL_ADVANCE_REPAYMENT.value), ("operation", "create")),
            min_count=1, max_count=1,
        ))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), tuple(permits),
                      frozenset({"repayment", "voucher"}), proven_replay_refs=prior)


def _read_unallocated(cmd, db, result, scope: LedgerScope):
    from commands.impact_runtime import verify_gl_ownership
    from models import PersonalAdvanceRepayment, BankTransaction
    from models_finance import AccountMove

    rid = result["entity_id"]
    repayment = db.query(PersonalAdvanceRepayment).filter_by(
        account_id=scope.account_id, id=rid, advance_id=None, is_reversed=False).first()
    if repayment is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "原次待分配偿还记录无法核实"})
    tx = db.query(BankTransaction).filter_by(account_id=scope.account_id,
                                            id=cmd.data.bank_transaction_id).first()
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    exact = (tx is not None and repayment.bank_transaction_id == tx.id
             and repayment.bank_account_id == tx.bank_account_id and repayment.amount_l1 == tx.amount_l1
             and _day(repayment.repayment_date_l1) == _day(tx.transaction_date_l1))
    moves = db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id, source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
        source_id=rid, is_reversal=False, state=AccountMoveState.POSTED,
    ).all()
    if len(moves) != 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "偿还认领没有唯一实际原凭证"})
    return (
        ResultProof("repayment", RowRef("personal_advance_repayments", repayment.id), scope, exact),
        ResultProof("voucher", RowRef("account_moves", moves[0].id), scope,
                    moves[0].date_l1 == _day(repayment.repayment_date_l1)),
    )


def _observe_unallocated(db, records, scope: LedgerScope):
    from models import PersonalAdvanceRepayment, BankTransaction

    journal_records = tuple(r for r in records if r.get("table") != "personal_advance_repayments")
    observed, errors = observe_journal_posting(
        db, journal_records, scope,
        source_models={EntityType.PERSONAL_ADVANCE_REPAY.value:
                       (PersonalAdvanceRepayment, "personal_advance_repayments")},
        audit_targets={EntityType.PERSONAL_ADVANCE_REPAYMENT.value: "personal_advance_repayments"},
    )
    writes, failures = list(observed), list(errors)
    for record in records:
        if record.get("table") != "personal_advance_repayments":
            continue
        identity = record.get("row_id")
        if record.get("operation") != "insert" or type(identity) is not int or identity <= 0:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", "personal_advance_repayments"))
            continue
        row = RowRef("personal_advance_repayments", identity)
        facts = record.get("after", {})
        tx_id = facts.get("bank_transaction_id")
        tx = db.get(BankTransaction, tx_id) if type(tx_id) is int and tx_id > 0 else None
        if (facts.get("account_id") != scope.account_id or tx is None or tx.account_id != scope.account_id
                or facts.get("bank_account_id") != tx.bank_account_id or facts.get("repayment_date_l1") is None):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", row.table, row)); continue
        writes.append(ObservedWrite(
            row.table, row, Operation.INSERT, WriteRole.FACT, scope,
            frozenset({_day(facts["repayment_date_l1"])}), record["changed_fields"],
            frozenset({RowRef("bank_transactions", tx.id), RowRef("bank_accounts", tx.bank_account_id)}),
            attributes=tuple((key, facts.get(key)) for key in ("advance_id", "allocation_status", "is_reversed")),
        ))
    return tuple(writes), tuple(failures)


UNALLOCATED_REPAYMENT_IMPACT = ImpactDecl(_resolve_unallocated, _read_unallocated, _observe_unallocated)
