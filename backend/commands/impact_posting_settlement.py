"""Shared actual automatic posting settlement effects; no duplicate matching formula."""
from commands.impact_contract import ImpactViolation, ObservedWrite, Operation, RowRef, WritePermit, WriteRole
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount


def posting_settlement_permits(db, scope, move_type, journal, keys, *, voucher_slot="voucher"):
    from services.journal_layout import JournalLayoutBuilder
    from engine_receivable import ReceivableEngine, RECONCILABLE_ACCOUNT_TYPES
    rows, _, _ = JournalLayoutBuilder(db).build(move_type, journal)
    engine = ReceivableEngine(db)
    candidates, new_accounts = {}, {}
    for row in rows:
        if not row.get("partner_id") or not row.get("partner_type"):
            continue
        account = db.query(LedgerAccount).filter_by(ledger_id=scope.gl_ledger_id, code=row["account_code"]).one()
        if account.account_type not in RECONCILABLE_ACCOUNT_TYPES:
            continue
        found = engine.candidate_lines_for_identity(ledger_id=scope.gl_ledger_id, partner_id=row["partner_id"],
                    partner_type=row["partner_type"], account_type=account.account_type, is_debit=row["debit"] > 0)
        source_keys = engine.linked_key_sets_for_moves({line.move_id for line, _ in found})
        for line, _ in found:
            if engine._candidate_allowed(line, source_keys, keys, bool(keys)):
                candidates[line.id] = line
                new_accounts.setdefault(account.id, set()).add(line.id)
    permits = []
    for line in candidates.values():
        ref = RowRef("account_move_lines", line.id)
        permits.extend((WritePermit(f"settle_line_{line.id}", ref.table, Operation.UPDATE, WriteRole.SETTLEMENT,
                                    row_refs=frozenset({ref}), relation_slots=(voucher_slot,),
                                    fields=frozenset({"reconciled", "amount_residual_l2"}), max_count=1),
                        WritePermit(f"settle_relation_{line.id}", "account_partial_reconciles", Operation.INSERT,
                                    WriteRole.SETTLEMENT, relation_refs=frozenset({ref}),
                                    relation_slots=(voucher_slot,), max_count=1)))
    for account_id, candidate_ids in new_accounts.items():
        permits.append(WritePermit(f"new_settlement_{account_id}", "account_move_lines", Operation.UPDATE,
                       WriteRole.SETTLEMENT, relation_refs=frozenset({RowRef("ledger_accounts", account_id)}),
                       relation_slots=(voucher_slot,), expected_attrs=(("is_new_voucher_line", True),),
                       fields=frozenset({"reconciled", "amount_residual_l2"}), max_count=len(candidate_ids)))
    return permits



def observe_posting_settlement(db, records, scope, move):
    """Real inserted partials and changed lines: same ledger/account and exactly one actual new voucher."""
    writes, failures = [], []
    voucher, day = RowRef("account_moves", move.id), move.date_l1
    line_relations = set()
    for record in records:
        if record.get("table") != "account_partial_reconciles":
            continue
        if record.get("operation") != "insert":
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", "account_partial_reconciles")); continue
        partial = db.get(AccountPartialReconcile, record["row_id"])
        if partial is None or partial.ledger_id != scope.gl_ledger_id:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_partial_reconciles")); continue
        lines = [db.get(AccountMoveLine, line_id) for line_id in (partial.debit_move_id, partial.credit_move_id)]
        if not all(lines) or sum(line.move_id == move.id for line in lines) != 1:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles")); continue
        owners = [(db.get(AccountMove, line.move_id), db.get(LedgerAccount, line.ledger_account_id)) for line in lines]
        if any(v is None or account is None or v.ledger_id != scope.gl_ledger_id or account.ledger_id != scope.gl_ledger_id
               for v, account in owners):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_partial_reconciles")); continue
        line_relations.update(line.id for line in lines)
        target = next(line for line in lines if line.move_id != move.id)
        writes.append(ObservedWrite("account_partial_reconciles", RowRef("account_partial_reconciles", partial.id),
                      Operation.INSERT, WriteRole.SETTLEMENT, scope, frozenset({day}), record["changed_fields"],
                      frozenset({voucher, RowRef("account_move_lines", target.id)})))
    for record in records:
        if record.get("table") != "account_move_lines" or record.get("operation") != "update": continue
        identity=record.get("row_id")
        if identity not in line_relations:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_move_lines"));continue
        line=db.get(AccountMoveLine,identity)
        writes.append(ObservedWrite("account_move_lines",RowRef("account_move_lines",identity),Operation.UPDATE,
            WriteRole.SETTLEMENT,scope,frozenset({day}),record["changed_fields"],
            frozenset({voucher,RowRef("ledger_accounts",line.ledger_account_id)}),
            attributes=(("is_new_voucher_line",line.move_id==move.id),)))
    return tuple(writes),tuple(failures),frozenset(line_relations)
