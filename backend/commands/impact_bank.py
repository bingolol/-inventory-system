"""T7 bank registration declaration adapter; no separate transaction or accounting.

The shared dispatcher supplies the authenticated scope. This draft is not
enabled until the T1/T5 integration and actual impact verifier are in place.
"""
from enums import AccountMoveState
from operation_result import EntityType

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, LedgerScope, Operation, ResultProof,
    RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from commands.impact_journal import (
    VOUCHER_SLOT, journal_day, journal_layout_permits, observe_journal_posting,
)


# Internal transaction-result proof slots, not RelatedDocumentKind display values.
BANK_TRANSACTION_SLOT = "bank_transaction"


def _resolve_bank_registration(cmd, db, scope: LedgerScope):
    from engine_bank import BankEngine

    bank = BankEngine(db, scope.account_id).require_account(cmd.data.bank_account_id, lock=True)
    if cmd.account_id != scope.account_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "命令所属账本与授权账本不一致"})
    bank_ref = RowRef("bank_accounts", bank.id)
    from services.bank_action_source import resolve_bank_slip
    existing = resolve_bank_slip(db, scope.account_id, cmd.data)
    return ImpactPlan(
        "CreateBankTransaction", scope, ImpactKind.POSTING,
        frozenset({journal_day(cmd.data.transaction_date)}),
        (
            WritePermit("bank_fact", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                        result_slot=BANK_TRANSACTION_SLOT, relation_refs=frozenset({bank_ref}),
                        min_count=1, max_count=1),
            WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                        row_refs=frozenset({bank_ref}), relation_slots=(BANK_TRANSACTION_SLOT,),
                        fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
            WritePermit("operation_receipt", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                        relation_slots=(BANK_TRANSACTION_SLOT,), min_count=1, max_count=1),
        ),
        frozenset({BANK_TRANSACTION_SLOT}),
        proven_replay_refs=((BANK_TRANSACTION_SLOT, RowRef("bank_transactions", existing.id)),) if existing else (),
    )


def _read_bank_registration(cmd, db, result, scope: LedgerScope):
    from models import BankTransaction
    from services.bank_action_source import bank_slip_matches, resolve_bank_slip

    ref = RowRef("bank_transactions", result.id)
    tx = db.query(BankTransaction).filter_by(id=result.id, account_id=scope.account_id).first()
    # Same existing exact business-facts matcher as the idempotency gate, not
    # another formula. Do not trust result's claimed business fields or account.
    keyed = (cmd.data.client_request_id_l1 or "").strip()
    existing = resolve_bank_slip(db, scope.account_id, cmd.data) if keyed else None
    exact_facts = (
        existing is not None and existing.id == ref.id
        if keyed else tx is not None and bank_slip_matches(tx, cmd.data)
    )
    exists = (
        tx is not None
        and tx.bank_account_id == cmd.data.bank_account_id
        and tx.source_type is None and tx.source_id is None
        and exact_facts
    )
    return (ResultProof(BANK_TRANSACTION_SLOT, ref, scope, exists),)


def observe_bank_registration(db, records, scope: LedgerScope):
    """Adapt actual UoW observations, not request inputs or handler assertions.

    Bank balances carry no business date. Their date and parent relation are
    provable only from the single actual same-frame bank fact, never from the
    requested day. Unexpected Core/ORM writes are returned as violations.
    """
    from commands.impact_contract import ImpactViolation, ObservedWrite

    violations, writes = [], []
    flows = {}
    for record in records:
        if record.get("table") != "bank_transactions" or record.get("operation") != "insert":
            continue
        facts = record.get("after", {})
        number = record.get("row_id")
        if type(number) is int and number > 0:
            flows[number] = facts

    for record in records:
        table, number = record.get("table"), record.get("row_id")
        operation = record.get("operation")
        if not table or type(number) is not int or number <= 0 or operation not in ("insert", "update", "delete"):
            violations.append(ImpactViolation("UNOBSERVED_WRITE", table or "", detail="unresolved DML"))
            continue
        row = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        observed_owner = after.get("account_id", before.get("account_id"))
        if observed_owner != scope.account_id or (
            operation != "insert" and before.get("account_id") != scope.account_id
        ):
            violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        if table == "bank_transactions" and operation == "insert":
            bank_id = after.get("bank_account_id")
            day = after.get("transaction_date_l1")
            if type(bank_id) is not int or bank_id <= 0 or day is None:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, row))
                continue
            writes.append(ObservedWrite(table, row, Operation.INSERT, WriteRole.FACT, scope,
                                        frozenset({journal_day(day)}),
                                        record["changed_fields"], frozenset({RowRef("bank_accounts", bank_id)})))
        elif table == "bank_accounts" and operation == "update":
            related = [
                (tid, facts) for tid, facts in flows.items()
                if facts.get("account_id") == observed_owner and facts.get("bank_account_id") == number
            ]
            if len(related) != 1 or related[0][1].get("transaction_date_l1") is None:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, row,
                                                   detail="balance lacks a unique actual bank fact"))
                continue
            tid, facts = related[0]
            writes.append(ObservedWrite(
                table, row, Operation.UPDATE, WriteRole.DERIVED, scope,
                frozenset({journal_day(facts["transaction_date_l1"])}), record["changed_fields"],
                frozenset({RowRef("bank_transactions", tid)}),
            ))
        elif table == "operation_logs" and operation == "insert":
            target = after.get("entity_id")
            if after.get("entity_type") != "bank_transaction" or type(target) is not int or target <= 0:
                violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row,
                                                   detail="unexpected audit target"))
                continue
            writes.append(ObservedWrite(table, row, Operation.INSERT, WriteRole.AUDIT, scope,
                                        related=frozenset({RowRef("bank_transactions", target)})))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row))
    return tuple(writes), tuple(violations)


BANK_REGISTRATION_IMPACT = ImpactDecl(
    _resolve_bank_registration, _read_bank_registration, observe_bank_registration,
)


# Bank-origin rules supply the bank fee kind and direction/amount payload.
def _bank_journal_permits(db, scope, day, direction=None, amount=None, *, original=None,
                          financial_type=None, source_type=EntityType.BANK_ENTRY.value, source_slot=BANK_TRANSACTION_SLOT,
                          source_payload=None):
    return journal_layout_permits(
        db, scope, day, original=original, financial_type=financial_type or EntityType.BANK_FEE_ENTRY,
        source_type=source_type, source_slot=source_slot,
        source_payload=source_payload if source_payload is not None else {"amount": amount, "direction": direction},
    )


def _resolve_bank_posting(cmd, db, scope: LedgerScope):
    from services.bank_action_source import require_bank_recognition_source, require_new_bank_entry_source
    from engine_bank import BankEngine
    from enums import BankEntryKind

    recognized = type(cmd).__name__ == "RecognizeBankTransaction"
    if recognized:
        tx, bank, existing = require_bank_recognition_source(
            db, cmd.account_id, cmd.bank_transaction_id, cmd.data.entry_type if cmd.data else "", lock=True,
        )
        day, amount, kind = journal_day(tx.transaction_date_l1), tx.amount_l1, cmd.data.entry_type
        audit_type, audit_slot = EntityType.BANK_FEE_ENTRY.value, VOUCHER_SLOT
    else:
        require_new_bank_entry_source(db, cmd.account_id, cmd.entry_type, cmd.bank_account_id, lock=True)
        bank = BankEngine(db, scope.account_id).require_account(cmd.bank_account_id, lock=True)
        day, amount, kind = journal_day(cmd.transaction_date), cmd.amount, cmd.entry_type
        existing = None
        audit_type, audit_slot = EntityType.BANK_ENTRY.value, BANK_TRANSACTION_SLOT
    if kind not in (BankEntryKind.BANK_FEE, BankEntryKind.INTEREST_INCOME):
        raise BusinessError(code=ErrorCode.BANK_ENTRY_KIND_INVALID,
                            data={"entry_type": kind, "valid_values_text": "interest_income / bank_fee"})
    direction = "in" if kind == BankEntryKind.INTEREST_INCOME else "out"
    bank_ref = RowRef("bank_accounts", bank.id)
    permits = []
    prior = ()
    if not recognized:
        permits.extend((
            WritePermit("bank_fact", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                        result_slot=BANK_TRANSACTION_SLOT, relation_refs=frozenset({bank_ref}),
                        min_count=1, max_count=1),
            WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                        row_refs=frozenset({bank_ref}), relation_slots=(BANK_TRANSACTION_SLOT,),
                        fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        ))
    if existing is not None:
        prior = ((BANK_TRANSACTION_SLOT, RowRef("bank_transactions", tx.id)),
                 (VOUCHER_SLOT, RowRef("account_moves", existing.id)))
    else:
        permits.extend(_bank_journal_permits(db, scope, day, direction, amount))
    permits.append(WritePermit(
        "audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=(audit_slot,), expected_attrs=(("entity_type", audit_type),),
        min_count=1, max_count=1,
    ))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}),
                      tuple(permits), frozenset({BANK_TRANSACTION_SLOT, VOUCHER_SLOT}),
                      proven_replay_refs=prior)


def _read_bank_posting(cmd, db, result, scope: LedgerScope):
    from commands.impact_runtime import verify_gl_ownership
    from models import BankTransaction
    from models_finance import AccountMove
    from utils import _d

    recognized = type(cmd).__name__ == "RecognizeBankTransaction"
    tx_id = cmd.bank_transaction_id if recognized else result["entity_id"]
    tx = db.query(BankTransaction).filter_by(id=tx_id, account_id=scope.account_id).first()
    if tx is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "银行原始流水回读失败"})
    kind = cmd.data.entry_type if recognized else cmd.entry_type
    direction = "inflow" if kind == "interest_income" else "outflow"
    exact = (tx.source_type is None and tx.source_id is None and tx.transaction_type == direction)
    if not recognized:
        exact = exact and (tx.bank_account_id == cmd.bank_account_id
                           and journal_day(tx.transaction_date_l1) == journal_day(cmd.transaction_date)
                           and _d(tx.amount_l1) == _d(cmd.amount))
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    moves = db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id, source_type=EntityType.BANK_ENTRY.value, source_id=tx.id,
        is_reversal=False, state=AccountMoveState.POSTED,
    ).all()
    if len(moves) != 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "银行流水应有且仅有一张有效原凭证"})
    move = moves[0]
    voucher_ok = (move.move_type == EntityType.BANK_FEE_ENTRY.value and move.date_l1 == journal_day(tx.transaction_date_l1)
                  and (not recognized or result["data"]["move_id"] == move.id))
    return (
        ResultProof(BANK_TRANSACTION_SLOT, RowRef("bank_transactions", tx.id), scope, exact),
        ResultProof(VOUCHER_SLOT, RowRef("account_moves", move.id), scope, voucher_ok),
    )


def observe_bank_and_journal_posting(db, records, scope: LedgerScope, *, source_models,
                                    audit_targets, partner_models=None, source_resolvers=None):
    """Compose actual bank effects and the shared GL observer, using explicit domain sources."""
    bank_records = tuple(r for r in records if r.get("table") in ("bank_transactions", "bank_accounts"))
    journal_records = tuple(r for r in records if r.get("table") not in ("bank_transactions", "bank_accounts"))
    bank_writes, bank_errors = observe_bank_registration(db, bank_records, scope)
    journal_writes, journal_errors = observe_journal_posting(
        db, journal_records, scope, source_models=source_models, audit_targets=audit_targets,
        partner_models=partner_models, source_resolvers=source_resolvers,
    )
    return (*bank_writes, *journal_writes), (*bank_errors, *journal_errors)


def observe_bank_posting(db, records, scope: LedgerScope, *, source_models=None, audit_targets=None,
                         partner_models=None, source_resolvers=None):
    """Bank-origin posting adapter; bank source/audit defaults remain confined here."""
    from models import BankTransaction

    return observe_bank_and_journal_posting(
        db, records, scope, source_models=source_models or {"bank_entry": (BankTransaction, "bank_transactions")},
        audit_targets=audit_targets or {"bank_fee_entry": "account_moves", "bank_entry": "bank_transactions",
                                        "bank_transaction": "bank_transactions"},
        partner_models=partner_models, source_resolvers=source_resolvers,
    )


BANK_POSTING_IMPACT = ImpactDecl(_resolve_bank_posting, _read_bank_posting, observe_bank_posting)


def _resolve_bank_reverse(cmd, db, scope: LedgerScope):
    from services.bank_source import original_bank_move, reject_linked
    from services.bank_action_source import require_bank_reverse_source
    tx, authority = require_bank_reverse_source(db, cmd.account_id, cmd.bank_transaction_id)
    existing = original_bank_move(db, tx)
    day = journal_day(tx.transaction_date_l1)
    dates = {day}
    permits = [
        WritePermit("reverse_original", "bank_transactions", Operation.UPDATE, WriteRole.FACT,
                    row_refs=frozenset({RowRef("bank_transactions", tx.id)}),
                    relation_slots=("mirror",), fields=frozenset({"is_reversed", "reversed_at"}),
                    min_count=1, max_count=1),
        WritePermit("bank_mirror", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                    result_slot="mirror", relation_refs=frozenset({RowRef("bank_accounts", tx.bank_account_id)}),
                    relation_slots=(BANK_TRANSACTION_SLOT,), min_count=1, max_count=1),
        WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                    row_refs=frozenset({RowRef("bank_accounts", tx.bank_account_id)}),
                    relation_slots=("mirror",), fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        WritePermit("audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=(BANK_TRANSACTION_SLOT,),
                    expected_attrs=(("entity_type", "bank_transaction"), ("operation", "reverse")),
                    min_count=1, max_count=1),
    ]
    slots = {BANK_TRANSACTION_SLOT, "mirror"}
    prior = []
    if existing is not None:
        from commands.impact_runtime import verify_gl_ownership
        verify_gl_ownership(db, scope, existing.ledger_id)
        dates.add(existing.date_l1)
        slots.add(VOUCHER_SLOT)
        if authority["status"] != "reversed":
            permits.extend(_bank_journal_permits(db, scope, existing.date_l1, original=existing))
    if authority["status"] == "reversed":
        prior.extend(((BANK_TRANSACTION_SLOT, RowRef("bank_transactions", tx.id)),
                      ("mirror", RowRef("bank_transactions", authority["reversal_transaction_id"]))))
        if existing is not None:
            from models_finance import AccountMove
            reverse = db.query(AccountMove).filter_by(
                ledger_id=scope.gl_ledger_id, reversed_entry_id=existing.id, is_reversal=True, state=AccountMoveState.POSTED
            ).all()
            if len(reverse) != 1:
                reject_linked(tx)
            prior.append((VOUCHER_SLOT, RowRef("account_moves", reverse[0].id)))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.REVERSAL, frozenset(dates),
                      tuple(permits), frozenset(slots), proven_replay_refs=tuple(prior))


def _read_bank_reverse(cmd, db, result, scope: LedgerScope):
    from services.bank_source import get_bank_transaction, original_bank_move, resolve_bank_sources
    from models_finance import AccountMove
    from commands.impact_runtime import verify_gl_ownership

    original = get_bank_transaction(db, scope.account_id, cmd.bank_transaction_id)
    if original is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "无法回读冲红原流水"})
    authority = resolve_bank_sources(db, scope.account_id, [original])[original.id]
    mirror_id = authority["reversal_transaction_id"]
    if authority["status"] != "reversed" or not mirror_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "冲红原次实际资金镜像证据未完整"})
    mirror = get_bank_transaction(db, scope.account_id, mirror_id)
    proof = [
        ResultProof(BANK_TRANSACTION_SLOT, RowRef("bank_transactions", original.id), scope,
                    original.is_reversed and result["bank_transaction_id"] == original.id),
        ResultProof("mirror", RowRef("bank_transactions", mirror_id), scope,
                    mirror is not None and mirror.source_id == original.id and mirror.source_type == EntityType.REVERSAL.value),
    ]
    move = original_bank_move(db, original)
    if move is not None:
        verify_gl_ownership(db, scope, move.ledger_id)
        reverse = db.query(AccountMove).filter_by(
            ledger_id=scope.gl_ledger_id, reversed_entry_id=move.id, is_reversal=True, state=AccountMoveState.POSTED,
            source_type=EntityType.BANK_ENTRY.value, source_id=original.id,
        ).all()
        if len(reverse) != 1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "冲红原次实际反向凭证未唯一落库"})
        proof.append(ResultProof(VOUCHER_SLOT, RowRef("account_moves", reverse[0].id), scope,
                                 reverse[0].date_l1 == move.date_l1))
    return tuple(proof)


def observe_bank_reverse(db, records, scope: LedgerScope):
    from commands.impact_contract import ImpactViolation, ObservedWrite
    from services.bank_source import get_bank_transaction

    journal_records = tuple(r for r in records if r.get("table") not in ("bank_transactions", "bank_accounts"))
    observed, errors = observe_bank_posting(db, journal_records, scope)
    writes, failures = list(observed), list(errors)
    mirrored = {}
    for record in records:
        if record.get("table") == "bank_transactions" and record.get("operation") == "insert":
            mirror = get_bank_transaction(db, scope.account_id, record.get("row_id"))
            if mirror is not None and mirror.source_type == EntityType.REVERSAL.value:
                mirrored[mirror.id] = mirror
    for record in records:
        table = record.get("table")
        if table not in ("bank_accounts", "bank_transactions"):
            continue
        identity, operation = record.get("row_id"), record.get("operation")
        if type(identity) is not int or identity <= 0 or operation not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table)); continue
        row = RowRef(table, identity)
        before, after = record.get("before", {}), record.get("after", {})
        if after.get("account_id") != scope.account_id or (
            operation == "update" and before.get("account_id") != scope.account_id
        ):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        related, dates = set(), set()
        role = WriteRole.FACT
        if table == "bank_transactions" and operation == "insert":
            mirror = mirrored.get(identity)
            if mirror is None or not mirror.source_id:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            original = get_bank_transaction(db, scope.account_id, mirror.source_id)
            if original is None or original.bank_account_id != mirror.bank_account_id:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
            related.update((RowRef("bank_transactions", original.id), RowRef("bank_accounts", mirror.bank_account_id)))
            dates.add(journal_day(mirror.transaction_date_l1))
        elif table == "bank_transactions":
            mirrors = [m for m in mirrored.values() if m.source_id == identity]
            if len(mirrors) != 1 or after.get("is_reversed") is not True or before.get("is_reversed") is not False:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related.add(RowRef("bank_transactions", mirrors[0].id))
            dates.add(journal_day(after["transaction_date_l1"]))
        else:
            role = WriteRole.DERIVED
            mirrors = [m for m in mirrored.values() if m.bank_account_id == identity]
            if len(mirrors) != 1:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related.add(RowRef("bank_transactions", mirrors[0].id))
            dates.add(journal_day(mirrors[0].transaction_date_l1))
        writes.append(ObservedWrite(table, row, Operation(operation), role, scope,
                                    frozenset(dates), record["changed_fields"], frozenset(related)))
    return tuple(writes), tuple(failures)


BANK_REVERSE_IMPACT = ImpactDecl(_resolve_bank_reverse, _read_bank_reverse, observe_bank_reverse)
