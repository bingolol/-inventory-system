"""Shared physical voucher impact, independent of concrete banking or business domains.

This is the observation/permit boundary, not a second posting or accounting
engine. Sources and audits come from explicit domain adapters; authorization
and final effect comparison stay in the same command/UoW.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from commands.impact_contract import LedgerScope, Operation, RowRef, WritePermit, WriteRole
from errors import BusinessError, ErrorCode
from lineage import reads
from models_finance import LedgerAccountBalance
from operation_result import EntityType


VOUCHER_SLOT = "voucher"


def journal_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return datetime.fromisoformat(str(value)).date()


def journal_layout_permits(db, scope, day, *, source_type, source_slot,
                           original=None, financial_type=None, source_payload=None):
    """Build a GL permit from explicit business facts, never a bank-specific default."""
    from services.journal_layout import JournalLayoutBuilder
    from commands.impact_runtime import verify_gl_ownership

    ledger_id = scope.gl_ledger_id
    if ledger_id is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "总账真实归属尚未核实"})
    verify_gl_ownership(db, scope, ledger_id)
    engine = JournalLayoutBuilder(db)
    if original is None and (financial_type is None or source_payload is None):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "凭证范围必须提供明确业务类型与来源事实"})
    move_type = EntityType.REVERSE_ENTRY if original is not None else financial_type
    posting_source = {"original_move_id": original.id} if original is not None else source_payload
    lines, journal_code, _ = engine.build(move_type, posting_source)
    account_ids = [engine.account_id(ledger_id, line["account_code"]) for line in lines]
    line_layout = tuple((account_id, line.get("partner_id"), line.get("partner_type"))
                        for account_id, line in zip(account_ids, lines))
    line_amounts = tuple((line["debit"], line["credit"]) for line in lines)
    return journal_scope_permits(
        db, scope, day, move_type, journal_code, account_ids,
        source_type=source_type, source_slot=source_slot, original=original, line_layout=line_layout,
        line_amounts=line_amounts,
    )


def _exact_journal_groups(account_ids, line_layout, line_amounts, zero_balance_accounts=None):
    """Validate independently supplied layout and monetary values; no DB reads."""
    from collections import Counter

    counts = Counter(account_ids)
    if (line_layout is None or line_amounts is None
            or len(line_layout) != len(line_amounts) or not line_layout):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "凭证必须按实际业务来源声明每行会计科目、往来、借方和贷方金额"})
    if Counter(a for a, _, _ in line_layout) != counts:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "凭证分录科目范围与原往来事实不一致"})
    try:
        amounts = tuple((Decimal(str(debit)), Decimal(str(credit)))
                        for debit, credit in line_amounts)
        # Do not invent rounding at the impact boundary: the accounting
        # source must already express its actual persisted monetary precision.
        if any(not value.is_finite() or value != value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
               for pair in amounts for value in pair):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "凭证借贷金额不明确或不能精确表示到账簿分位"})
    except (InvalidOperation, TypeError, ValueError):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "凭证借贷金额不明确或不能精确表示到账簿分位"}) from None
    effect_accounts = {account_id for (account_id, _, _), pair in zip(line_layout, amounts)
                       if pair != (Decimal(0), Decimal(0))}
    exact_zero_accounts = frozenset(counts) - effect_accounts
    if zero_balance_accounts is not None and zero_balance_accounts != exact_zero_accounts:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "零金额科目与实际声明分录的借贷金额不一致"})
    grouped = Counter((*layout, *pair) for layout, pair in zip(line_layout, amounts))
    return counts, grouped, exact_zero_accounts


def journal_scope_permits(db, scope, day, move_type, journal_code, account_ids, *,
                           source_type, source_slot, original=None, line_layout=None, line_partner_slots=None,
                           line_amounts=None, zero_balance_accounts=None):
    """Physical GL effects: exact multiset of accounts, partners and both amounts.

    Each entry in line_amounts corresponds to the same-index entry in
    line_layout. Amounts must be representable at the stored cent precision.
    Identical complete groups share a count; distinct amounts must not match
    the same permit. The zero-only cache rule derives from those exact lines,
    never an optional-account hint or missing source amount.
    """
    from models_finance import LedgerAccountBalance, VoucherSequence
    from commands.impact_runtime import verify_gl_ownership

    counts, grouped, zero_balance_accounts = _exact_journal_groups(
        account_ids, line_layout, line_amounts, zero_balance_accounts)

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
                    result_slot=VOUCHER_SLOT, relation_slots=(source_slot,), relation_refs=prior_move,
                    expected_attrs=expected_move,
                    min_count=1, max_count=1),
        WritePermit("post_voucher", "account_moves", Operation.UPDATE, WriteRole.FACT,
                    row_slot=VOUCHER_SLOT, relation_slots=(source_slot,), fields=frozenset({"state"}),
                    expected_attrs=(("state", "posted"),), min_count=1, max_count=1),
    ]
    for offset, ((account_id, partner_id, partner_type, debit, credit), number) in enumerate(grouped.items()):
        account_ref = RowRef("ledger_accounts", account_id)
        partner_slot = (line_partner_slots or {}).get(partner_type) if partner_id is None else None
        slots = (VOUCHER_SLOT, partner_slot) if partner_slot else (VOUCHER_SLOT,)
        attrs = (("partner_type", partner_type),) if partner_slot else (
            ("partner_id", partner_id), ("partner_type", partner_type))
        attrs += (("debit_l2", debit), ("credit_l2", credit))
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
                relation_refs=frozenset({account_ref}), relation_slots=(VOUCHER_SLOT,),
                expected_attrs=(("balance_l4", Decimal("0")), ("debit_total_l4", Decimal("0")),
                                ("credit_total_l4", Decimal("0"))) if account_id in zero_balance_accounts else (),
                min_count=1, max_count=1,
            ))
        if account_id in zero_balance_accounts:
            # No UPDATE permit at all: an unexpected balance mutation is an
            # undeclared physical effect, not a permitted zero-or-one update.
            continue
        result.append(WritePermit(
            f"balance_{account_id}", "ledger_account_balances", Operation.UPDATE, WriteRole.DERIVED,
            row_refs=frozenset({RowRef("ledger_account_balances", balance.id)}) if balance else frozenset(),
            relation_refs=frozenset({account_ref}), relation_slots=(VOUCHER_SLOT,),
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
            relation_refs=frozenset({RowRef("ledgers", ledger_id)}), relation_slots=(VOUCHER_SLOT,),
            expected_attrs=sequence_attrs, min_count=1, max_count=1,
        ))
    result.append(WritePermit(
        "sequence", "voucher_sequences", Operation.UPDATE, WriteRole.DERIVED,
        row_refs=frozenset({RowRef("voucher_sequences", sequence.id)}) if sequence else frozenset(),
        relation_refs=frozenset({RowRef("ledgers", ledger_id)}), relation_slots=(VOUCHER_SLOT,),
        fields=frozenset({"last_number"}), expected_attrs=sequence_attrs, min_count=1, max_count=1,
    ))
    return tuple(result)


@reads(LedgerAccountBalance.balance_l4)
@reads(LedgerAccountBalance.debit_total_l4)
@reads(LedgerAccountBalance.credit_total_l4)
def observe_journal_posting(db, records, scope: LedgerScope, *, source_models, audit_targets,
                            partner_models=None, source_resolvers=None):
    """Resolve the actual GL source graph and exact same-ledger row ownership.

    AccountMoveLine dates come from their persisted parent voucher. GL balance
    and sequence dates/relations come from the actual observed posting.
    Do not read a current reported balance and call that an expected amount.
    Each business adapter explicitly supplies its source and audit targets.
    Non-GL physical records are errors, not silently skipped.
    """
    from commands.impact_contract import ImpactViolation, ObservedWrite
    from commands.impact_runtime import verify_gl_ownership
    from models_finance import AccountMove, LedgerAccount, AccountMoveLine

    source_resolvers = source_resolvers or {}
    writes, failures = [], []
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
            dates = frozenset({journal_day(facts["date_l1"])})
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
            dates = frozenset({journal_day(move.date_l1)})
            related.update((RowRef("account_moves", move.id), RowRef("ledger_accounts", account.id)))
            # Exact persisted numeric columns, not values repeated from the
            # executable request or from the proposed effect declaration.
            amounts = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).filter(
                AccountMoveLine.id == number, AccountMoveLine.move_id == move.id,
                AccountMoveLine.ledger_account_id == account.id).one_or_none()
            if amounts is None:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row));continue
            attrs = (("partner_id", facts.get("partner_id")), ("partner_type", facts.get("partner_type")),
                     ("debit_l2", amounts.debit_l2), ("credit_l2", amounts.credit_l2))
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
            dates = frozenset({journal_day(parents[0].date_l1)})
            related.update((RowRef("ledger_accounts", account.id), RowRef("account_moves", parents[0].id)))
            balances = db.query(LedgerAccountBalance.balance_l4, LedgerAccountBalance.debit_total_l4,
                                LedgerAccountBalance.credit_total_l4).filter(
                LedgerAccountBalance.id == number,
                LedgerAccountBalance.ledger_account_id == account.id).one_or_none()
            if balances is None:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row));continue
            attrs = (("balance_l4", balances.balance_l4), ("debit_total_l4", balances.debit_total_l4),
                     ("credit_total_l4", balances.credit_total_l4))
        elif table == "voucher_sequences":
            role = WriteRole.DERIVED
            if not owns_gl(facts.get("ledger_id")) or len(moves) != 1:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row, detail="sequence lacks unique posted source")); continue
            move = next(iter(moves.values()))
            journal, year = facts.get("journal_code"), facts.get("year")
            if not journal or year != move.date_l1.year or not move.name.startswith(f"{journal}-{year}-"):
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            dates = frozenset({journal_day(move.date_l1)})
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
