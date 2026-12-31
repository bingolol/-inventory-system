"""T7 bank registration declaration adapter; no separate transaction or accounting.

The shared dispatcher supplies the authenticated scope. This draft is not
enabled until the T1/T5 integration and actual impact verifier are in place.
"""
from operation_result import EntityType
from datetime import date, datetime

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, LedgerScope, Operation, ResultProof,
    RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return datetime.fromisoformat(str(value)).date()


def _resolve_bank_registration(cmd, db, scope: LedgerScope):
    from engine_bank import BankEngine

    bank = BankEngine(db, scope.account_id).require_account(cmd.data.bank_account_id, lock=True)
    if cmd.account_id != scope.account_id:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "命令所属账本与授权账本不一致"})
    bank_ref = RowRef("bank_accounts", bank.id)
    from commands.bank_commands import resolve_bank_slip
    existing = resolve_bank_slip(db, scope.account_id, cmd.data)
    return ImpactPlan(
        "CreateBankTransaction", scope, ImpactKind.POSTING,
        frozenset({_day(cmd.data.transaction_date)}),
        (
            WritePermit("bank_fact", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                        result_slot="bank_transaction", relation_refs=frozenset({bank_ref}),
                        min_count=1, max_count=1),
            WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                        row_refs=frozenset({bank_ref}), relation_slots=("bank_transaction",),
                        fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
            WritePermit("operation_receipt", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                        relation_slots=("bank_transaction",), min_count=1, max_count=1),
        ),
        frozenset({"bank_transaction"}),
        proven_replay_refs=(("bank_transaction", RowRef("bank_transactions", existing.id)),) if existing else (),
    )


def _read_bank_registration(cmd, db, result, scope: LedgerScope):
    from models import BankTransaction
    from commands.bank_commands import _bank_txn_payload_matches, resolve_bank_slip

    ref = RowRef("bank_transactions", result.id)
    tx = db.query(BankTransaction).filter_by(id=result.id, account_id=scope.account_id).first()
    # Same existing exact business-facts matcher as the idempotency gate, not
    # another formula. Do not trust result's claimed business fields or account.
    keyed = (cmd.data.client_request_id_l1 or "").strip()
    existing = resolve_bank_slip(db, scope.account_id, cmd.data) if keyed else None
    exact_facts = (
        existing is not None and existing.id == ref.id
        if keyed else tx is not None and _bank_txn_payload_matches(tx, cmd.data)
    )
    exists = (
        tx is not None
        and tx.bank_account_id == cmd.data.bank_account_id
        and tx.source_type is None and tx.source_id is None
        and exact_facts
    )
    return (ResultProof("bank_transaction", ref, scope, exists),)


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
                                        frozenset({_day(day)}),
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
                frozenset({_day(facts["transaction_date_l1"])}), record["changed_fields"],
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


# BANK_ENTRY creates the cash fact plus a journal; recognition only creates
# the journal against an existing exact fact. Both use the same journal
# template and durable impact adapter rather than a second set of accounts.
def _bank_journal_permits(db, scope, day, direction=None, amount=None, *, original=None,
                          financial_type=None, source_type=EntityType.BANK_ENTRY.value, source_slot="bank_transaction",
                          source_payload=None):
    from engine_journal import JournalEngine
    from commands.impact_runtime import verify_gl_ownership

    ledger_id = scope.gl_ledger_id
    if ledger_id is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "总账真实归属尚未核实"})
    verify_gl_ownership(db, scope, ledger_id)
    engine = JournalEngine(db)
    move_type = EntityType.REVERSE_ENTRY if original is not None else (financial_type or EntityType.BANK_FEE_ENTRY)
    posting_source = {"original_move_id": original.id} if original is not None else (
        source_payload if source_payload is not None else {"amount": amount, "direction": direction}
    )
    lines, journal_code, _ = engine._build(move_type, posting_source)
    account_ids = [engine._get_leaf_account_id(ledger_id, line["account_code"]) for line in lines]
    line_layout = tuple((account_id, line.get("partner_id"), line.get("partner_type"))
                        for account_id, line in zip(account_ids, lines))
    return _journal_scope_permits(
        db, scope, day, move_type, journal_code, account_ids,
        source_type=source_type, source_slot=source_slot, original=original, line_layout=line_layout,
    )


def _journal_scope_permits(db, scope, day, move_type, journal_code, account_ids, *,
                           source_type, source_slot, original=None, line_layout=None, line_partner_slots=None):
    """Physical GL effects shared by domain plans; account IDs come from actual policy."""
    from collections import Counter
    from models_finance import LedgerAccountBalance, VoucherSequence
    from commands.impact_runtime import verify_gl_ownership

    ledger_id = scope.gl_ledger_id
    verify_gl_ownership(db, scope, ledger_id)
    sequence = None if original is not None else db.query(VoucherSequence).filter_by(
        ledger_id=ledger_id, journal_code=journal_code, year=day.year).first()
    prior_move = frozenset({RowRef("account_moves", original.id)}) if original is not None else frozenset()
    expected_move = (("source_type", source_type), ("move_type", move_type.value),
                     ("state", "draft"), ("is_reversal", original is not None))
    if original is not None:
        expected_move += (("reversed_entry_id", original.id),)
    result = [
        WritePermit("voucher", "account_moves", Operation.INSERT, WriteRole.FACT,
                    result_slot="voucher", relation_slots=(source_slot,), relation_refs=prior_move,
                    expected_attrs=expected_move,
                    min_count=1, max_count=1),
        WritePermit("post_voucher", "account_moves", Operation.UPDATE, WriteRole.FACT,
                    row_slot="voucher", relation_slots=(source_slot,), fields=frozenset({"state"}),
                    expected_attrs=(("state", "posted"),), min_count=1, max_count=1),
    ]
    counts = Counter(account_ids)
    if line_layout is None:
        # Domains which derive only the exact account set may use this
        # form for unique lines. Split allocations must supply partner facts.
        if any(n != 1 for n in counts.values()):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "重复会计科目必须提供每组原分录的往来归属"})
        grouped = [((a, None, None), n, False) for a, n in counts.items()]
    else:
        if Counter(a for a, _, _ in line_layout) != counts:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "凭证分录科目范围与原往来事实不一致"})
        grouped = [(k, n, True) for k, n in Counter(line_layout).items()]
    for offset, ((account_id, partner_id, partner_type), number, explicit) in enumerate(grouped):
        account_ref = RowRef("ledger_accounts", account_id)
        partner_slot = (line_partner_slots or {}).get(partner_type) if explicit and partner_id is None else None
        slots = ("voucher", partner_slot) if partner_slot else ("voucher",)
        attrs = (("partner_type", partner_type),) if partner_slot else (
            (("partner_id", partner_id), ("partner_type", partner_type)) if explicit else ()
        )
        result.append(WritePermit(
            f"line_{account_id}_{offset}", "account_move_lines", Operation.INSERT, WriteRole.FACT,
            relation_refs=frozenset({account_ref}), relation_slots=slots,
            expected_attrs=attrs,
            min_count=number, max_count=number,
        ))
    for account_id, number in counts.items():
        account_ref = RowRef("ledger_accounts", account_id)
        balance = db.query(LedgerAccountBalance).filter_by(ledger_account_id=account_id).first()
        if balance is None:
            result.append(WritePermit(
                f"new_balance_{account_id}", "ledger_account_balances", Operation.INSERT, WriteRole.DERIVED,
                relation_refs=frozenset({account_ref}), relation_slots=("voucher",),
                min_count=1, max_count=1,
            ))
        result.append(WritePermit(
            f"balance_{account_id}", "ledger_account_balances", Operation.UPDATE, WriteRole.DERIVED,
            row_refs=frozenset({RowRef("ledger_account_balances", balance.id)}) if balance else frozenset(),
            relation_refs=frozenset({account_ref}), relation_slots=("voucher",),
            fields=frozenset({"balance_l4", "debit_total_l4", "credit_total_l4"}),
            min_count=1, max_count=number,
        ))
    # Existing reversal engine explicitly supplies move_name and never allocates
    # a new VoucherSequence; preserve that actual accounting contract.
    if original is not None:
        return tuple(result)
    sequence_attrs = (("journal_code", journal_code), ("year", day.year))
    if sequence is None:
        result.append(WritePermit(
            "new_sequence", "voucher_sequences", Operation.INSERT, WriteRole.DERIVED,
            relation_refs=frozenset({RowRef("ledgers", ledger_id)}), relation_slots=("voucher",),
            expected_attrs=sequence_attrs, min_count=1, max_count=1,
        ))
    result.append(WritePermit(
        "sequence", "voucher_sequences", Operation.UPDATE, WriteRole.DERIVED,
        row_refs=frozenset({RowRef("voucher_sequences", sequence.id)}) if sequence else frozenset(),
        relation_refs=frozenset({RowRef("ledgers", ledger_id)}), relation_slots=("voucher",),
        fields=frozenset({"last_number"}), expected_attrs=sequence_attrs, min_count=1, max_count=1,
    ))
    return tuple(result)


def _resolve_bank_posting(cmd, db, scope: LedgerScope):
    from commands.bank_commands import RecognizeBankTransactionHandler, _validate_new_bank_entry
    from engine_bank import BankEngine
    from enums import BankEntryKind

    recognized = type(cmd).__name__ == "RecognizeBankTransaction"
    if recognized:
        tx, bank, existing = RecognizeBankTransactionHandler.resolve(cmd, db, lock=True)
        day, amount, kind = _day(tx.transaction_date_l1), tx.amount_l1, cmd.data.entry_type
        audit_type, audit_slot = EntityType.BANK_FEE_ENTRY.value, "voucher"
    else:
        _validate_new_bank_entry(cmd, db)
        bank = BankEngine(db, scope.account_id).require_account(cmd.bank_account_id, lock=True)
        day, amount, kind = _day(cmd.transaction_date), cmd.amount, cmd.entry_type
        existing = None
        audit_type, audit_slot = EntityType.BANK_ENTRY.value, "bank_transaction"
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
                        result_slot="bank_transaction", relation_refs=frozenset({bank_ref}),
                        min_count=1, max_count=1),
            WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                        row_refs=frozenset({bank_ref}), relation_slots=("bank_transaction",),
                        fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        ))
    if existing is not None:
        prior = (("bank_transaction", RowRef("bank_transactions", tx.id)),
                 ("voucher", RowRef("account_moves", existing.id)))
    else:
        permits.extend(_bank_journal_permits(db, scope, day, direction, amount))
    permits.append(WritePermit(
        "audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=(audit_slot,), expected_attrs=(("entity_type", audit_type),),
        min_count=1, max_count=1,
    ))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}),
                      tuple(permits), frozenset({"bank_transaction", "voucher"}),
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
                           and _day(tx.transaction_date_l1) == _day(cmd.transaction_date)
                           and _d(tx.amount_l1) == _d(cmd.amount))
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    moves = db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id, source_type=EntityType.BANK_ENTRY.value, source_id=tx.id,
        is_reversal=False, state="posted",
    ).all()
    if len(moves) != 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "银行流水应有且仅有一张有效原凭证"})
    move = moves[0]
    voucher_ok = (move.move_type == EntityType.BANK_FEE_ENTRY.value and move.date_l1 == _day(tx.transaction_date_l1)
                  and (not recognized or result["data"]["move_id"] == move.id))
    return (
        ResultProof("bank_transaction", RowRef("bank_transactions", tx.id), scope, exact),
        ResultProof("voucher", RowRef("account_moves", move.id), scope, voucher_ok),
    )


def observe_bank_posting(db, records, scope: LedgerScope, *, source_models=None, audit_targets=None, partner_models=None, source_resolvers=None):
    """Resolve the actual GL source graph and exact same-ledger row ownership.

    AccountMoveLine dates come from their persisted parent voucher. GL balance
    and sequence dates/relations come from the actual observed posting.
    Do not read a current reported balance and call that an expected amount.
    """
    from commands.impact_contract import ImpactViolation, ObservedWrite
    from commands.impact_runtime import verify_gl_ownership
    from models import BankTransaction
    from models_finance import AccountMove, LedgerAccount, AccountMoveLine

    source_models = source_models or {"bank_entry": (BankTransaction, "bank_transactions")}
    source_resolvers = source_resolvers or {}
    audit_targets = audit_targets or {"bank_fee_entry": "account_moves", "bank_entry": "bank_transactions",
                                     "bank_transaction": "bank_transactions"}
    bank_records = tuple(r for r in records if r.get("table") in ("bank_transactions", "bank_accounts"))
    bank_writes, bank_errors = observe_bank_registration(db, bank_records, scope)
    writes, failures = list(bank_writes), list(bank_errors)
    moves = {}
    for record in records:
        if record.get("table") == "account_moves" and record.get("operation") == "insert":
            move = db.get(AccountMove, record.get("row_id"))
            if move is not None:
                moves[move.id] = move
    def owns_gl(gl_id):
        if gl_id != scope.gl_ledger_id or gl_id is None:
            return False
        verify_gl_ownership(db, scope, gl_id)
        return True
    for record in records:
        table, number = record.get("table"), record.get("row_id")
        operation = record.get("operation")
        if table in ("bank_transactions", "bank_accounts"):
            continue
        if not table or type(number) is not int or number <= 0 or operation not in ("insert", "update", "delete"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or "", detail="unresolved DML"))
            continue
        row = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        fields = record.get("changed_fields", frozenset())
        dates, related, attrs = frozenset(), set(), ()
        role = WriteRole.FACT
        if table == "account_moves":
            move = db.get(AccountMove, number)
            source_type = facts.get("source_type")
            source_identity = facts.get("source_id")
            resolver = source_resolvers.get(source_type)
            source_ref = None
            if resolver is not None:
                # A typed domain adapter must prove the persisted original relation;
                # there is no wildcard/amount fallback. Tax period hashes are not IDs.
                try:
                    source_ref = resolver(db, scope, facts, move)
                except BusinessError as exc:
                    failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row, detail=exc.message)); continue
            else:
                model_table = source_models.get(source_type)
                source_row = db.get(model_table[0], source_identity) if model_table and type(source_identity) is int else None
                owner_kind = model_table[2] if model_table and len(model_table) == 3 else "account"
                if source_row is not None and (
                    (owner_kind == "account" and getattr(source_row, "account_id", None) == scope.account_id)
                    or (owner_kind == "ledger" and owns_gl(getattr(source_row, "ledger_id", None)))
                ):
                    source_ref = RowRef(model_table[1], source_row.id)
            if (move is None or not owns_gl(facts.get("ledger_id"))
                    or (before and before.get("ledger_id") != scope.gl_ledger_id)
                    or not isinstance(source_ref, RowRef) or facts.get("date_l1") is None):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
            dates = frozenset({_day(facts["date_l1"])})
            related.add(source_ref)
            attrs = tuple((key, facts.get(key)) for key in
                          ("source_type", "move_type", "state", "is_reversal", "reversed_entry_id", "tax_declaration_id", "account_period_id", "source_id"))
            if facts.get("is_reversal"):
                original = db.get(AccountMove, facts.get("reversed_entry_id"))
                if (original is None or not owns_gl(original.ledger_id) or original.is_reversal
                        or original.state != "posted" or original.source_id != source_identity
                        or original.source_type != source_type):
                    failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
                related.add(RowRef("account_moves", original.id))
        elif table == "account_move_lines":
            move = moves.get(facts.get("move_id"))
            account = db.get(LedgerAccount, facts.get("ledger_account_id"))
            if move is None or account is None or not owns_gl(move.ledger_id) or not owns_gl(account.ledger_id):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
            dates = frozenset({_day(move.date_l1)})
            related.update((RowRef("account_moves", move.id), RowRef("ledger_accounts", account.id)))
            attrs = (("partner_id", facts.get("partner_id")), ("partner_type", facts.get("partner_type")))
            partner_type, partner_id = facts.get("partner_type"), facts.get("partner_id")
            mapped_partner = (partner_models or {}).get(partner_type)
            if mapped_partner is not None:
                partner = db.get(mapped_partner[0], partner_id) if type(partner_id) is int and partner_id > 0 else None
                if partner is None or partner.account_id != scope.account_id:
                    failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
                related.add(RowRef(mapped_partner[1], partner.id))
        elif table == "ledger_account_balances":
            role = WriteRole.DERIVED
            account = db.get(LedgerAccount, facts.get("ledger_account_id"))
            parents = [move for move in moves.values() if db.query(AccountMoveLine.id).filter_by(
                move_id=move.id, ledger_account_id=account.id if account else -1).first() is not None]
            if account is None or not owns_gl(account.ledger_id) or len(parents) != 1 or not owns_gl(parents[0].ledger_id):
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row, detail="balance lacks unique posted source")); continue
            dates = frozenset({_day(parents[0].date_l1)})
            related.update((RowRef("ledger_accounts", account.id), RowRef("account_moves", parents[0].id)))
        elif table == "voucher_sequences":
            role = WriteRole.DERIVED
            if not owns_gl(facts.get("ledger_id")) or len(moves) != 1:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row, detail="sequence lacks unique posted source")); continue
            move = next(iter(moves.values()))
            journal, year = facts.get("journal_code"), facts.get("year")
            if not journal or year != move.date_l1.year or not move.name.startswith(f"{journal}-{year}-"):
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            dates = frozenset({_day(move.date_l1)})
            related.update((RowRef("ledgers", scope.gl_ledger_id), RowRef("account_moves", move.id)))
            attrs = (("journal_code", journal), ("year", year))
        elif table == "operation_logs" and operation == "insert":
            role = WriteRole.AUDIT
            identity = facts.get("entity_id")
            kind = facts.get("entity_type")
            if facts.get("account_id") != scope.account_id or type(identity) is not int or identity <= 0:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
            target_table = audit_targets.get(kind)
            if target_table is None:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            related.add(RowRef(target_table, identity))
            attrs = (("entity_type", kind), ("operation", facts.get("operation")))
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
        writes.append(ObservedWrite(
            table, row, Operation(operation), role, scope, dates, fields, frozenset(related), attributes=attrs,
        ))
    return tuple(writes), tuple(failures)


BANK_POSTING_IMPACT = ImpactDecl(_resolve_bank_posting, _read_bank_posting, observe_bank_posting)


def _resolve_bank_reverse(cmd, db, scope: LedgerScope):
    from services.bank_source import original_bank_move, reject_linked
    from commands.finance_commands import _validate_bank_reverse
    tx, authority = _validate_bank_reverse(cmd, db)
    existing = original_bank_move(db, tx)
    day = _day(tx.transaction_date_l1)
    dates = {day}
    permits = [
        WritePermit("reverse_original", "bank_transactions", Operation.UPDATE, WriteRole.FACT,
                    row_refs=frozenset({RowRef("bank_transactions", tx.id)}),
                    relation_slots=("mirror",), fields=frozenset({"is_reversed", "reversed_at"}),
                    min_count=1, max_count=1),
        WritePermit("bank_mirror", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                    result_slot="mirror", relation_refs=frozenset({RowRef("bank_accounts", tx.bank_account_id)}),
                    relation_slots=("bank_transaction",), min_count=1, max_count=1),
        WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                    row_refs=frozenset({RowRef("bank_accounts", tx.bank_account_id)}),
                    relation_slots=("mirror",), fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        WritePermit("audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=("bank_transaction",),
                    expected_attrs=(("entity_type", "bank_transaction"), ("operation", "reverse")),
                    min_count=1, max_count=1),
    ]
    slots = {"bank_transaction", "mirror"}
    prior = []
    if existing is not None:
        from commands.impact_runtime import verify_gl_ownership
        verify_gl_ownership(db, scope, existing.ledger_id)
        dates.add(existing.date_l1)
        slots.add("voucher")
        if authority["status"] != "reversed":
            permits.extend(_bank_journal_permits(db, scope, existing.date_l1, original=existing))
    if authority["status"] == "reversed":
        prior.extend((("bank_transaction", RowRef("bank_transactions", tx.id)),
                      ("mirror", RowRef("bank_transactions", authority["reversal_transaction_id"]))))
        if existing is not None:
            from models_finance import AccountMove
            reverse = db.query(AccountMove).filter_by(
                ledger_id=scope.gl_ledger_id, reversed_entry_id=existing.id, is_reversal=True, state="posted"
            ).all()
            if len(reverse) != 1:
                reject_linked(tx)
            prior.append(("voucher", RowRef("account_moves", reverse[0].id)))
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
        ResultProof("bank_transaction", RowRef("bank_transactions", original.id), scope,
                    original.is_reversed and result["bank_transaction_id"] == original.id),
        ResultProof("mirror", RowRef("bank_transactions", mirror_id), scope,
                    mirror is not None and mirror.source_id == original.id and mirror.source_type == EntityType.REVERSAL.value),
    ]
    move = original_bank_move(db, original)
    if move is not None:
        verify_gl_ownership(db, scope, move.ledger_id)
        reverse = db.query(AccountMove).filter_by(
            ledger_id=scope.gl_ledger_id, reversed_entry_id=move.id, is_reversal=True, state="posted",
            source_type=EntityType.BANK_ENTRY.value, source_id=original.id,
        ).all()
        if len(reverse) != 1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "冲红原次实际反向凭证未唯一落库"})
        proof.append(ResultProof("voucher", RowRef("account_moves", reverse[0].id), scope,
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
            dates.add(_day(mirror.transaction_date_l1))
        elif table == "bank_transactions":
            mirrors = [m for m in mirrored.values() if m.source_id == identity]
            if len(mirrors) != 1 or after.get("is_reversed") is not True or before.get("is_reversed") is not False:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related.add(RowRef("bank_transactions", mirrors[0].id))
            dates.add(_day(after["transaction_date_l1"]))
        else:
            role = WriteRole.DERIVED
            mirrors = [m for m in mirrored.values() if m.bank_account_id == identity]
            if len(mirrors) != 1:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related.add(RowRef("bank_transactions", mirrors[0].id))
            dates.add(_day(mirrors[0].transaction_date_l1))
        writes.append(ObservedWrite(table, row, Operation(operation), role, scope,
                                    frozenset(dates), record["changed_fields"], frozenset(related)))
    return tuple(writes), tuple(failures)


BANK_REVERSE_IMPACT = ImpactDecl(_resolve_bank_reverse, _read_bank_reverse, observe_bank_reverse)
