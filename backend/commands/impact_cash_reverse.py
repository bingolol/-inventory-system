"""Original settlement reversal: one concrete original, mirror, GL and related status.

No alternate reversal arithmetic; the existing reversal engine remains responsible
for balances and exact amounts. The contract verifies its actual effects and links.
"""
from operation_result import EntityType
from sqlalchemy import or_

import models
from commands.impact_bank import _bank_journal_permits, _day, observe_bank_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
from services.personal_advance_link import get_linked_advance
from services.expense_payment_allocations import allocation_rows
from services.receivable_status import invoice_linked_customer_sale


def _kind(cmd):
    if type(cmd).__name__ == "ReverseReceipt": return models.Receipt, EntityType.RECEIPT.value, cmd.receipt_id, "收款"
    return models.Payment, EntityType.PAYMENT.value, cmd.payment_id, "付款"


def _reject(detail):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": detail})


def _original(cmd, db, scope):
    return _original_source(db, scope, *_kind(cmd))


def _original_source(db, scope, model, kind, identity, label):
    orig = db.get(model, identity) if type(identity) is int and identity > 0 else None
    if orig is None or orig.account_id != scope.account_id or orig.amount_l1 <= 0:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": label, "order_id": identity})
    day = _day(getattr(orig, f"{kind}_date_l1"))
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    original = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id, source_type=kind,
                    source_id=orig.id, is_reversal=False, state="posted").all()
    if len(original) != 1 or _day(original[0].date_l1) != day:
        raise _reject("原收付款与原凭证日期、来源不一致或不唯一")
    move = original[0]
    tx = db.get(models.BankTransaction, orig.bank_transaction_id) if orig.bank_transaction_id else None
    advance = get_linked_advance(db, scope.account_id, orig.id) if kind == "payment" else None
    if tx is not None:
        if (tx.account_id != scope.account_id or (orig.bank_account_id and tx.bank_account_id != orig.bank_account_id)
                or tx.source_type != kind or tx.source_id != orig.id or tx.amount_l1 != orig.amount_l1
                or tx.transaction_type != ("inflow" if kind == "receipt" else "outflow")
                or _day(tx.transaction_date_l1) != day):
            raise _reject("原收付款与原银行流水归属、期间、方向或金额不一致")
        bank = db.get(models.BankAccount, tx.bank_account_id)
        if bank is None or bank.account_id != scope.account_id:
            raise _reject("实际原资金账户不可核实")
    elif kind != "payment" or orig.payment_method != "private_advance" or not advance:
        from services.manual_cash_policy import require_manual_cash_writes_enabled
        require_manual_cash_writes_enabled()
        raise _reject("原收付款资金来源未核实")
    if advance and (advance.account_id != scope.account_id or advance.amount_l2 != orig.amount_l1
                    or _day(advance.advance_date_l1) != day):
        raise _reject("原付款垫付明细来源不一致")
    return orig, move, tx, advance, day


def _mirror(cmd, db, scope, orig, move, tx):
    model, kind, _, label = _kind(cmd)
    return _mirror_source(db, scope, orig, move, tx, model, kind, label)


def _mirror_source(db, scope, orig, move, tx, model, kind, label):
    mirrors = db.query(model).filter_by(account_id=scope.account_id, description=f"冲销{label} #{orig.id}").filter(model.amount_l1 < 0).all()
    reverts = db.query(AccountMove).filter_by(ledger_id=move.ledger_id, source_type=kind, source_id=orig.id,
                   reversed_entry_id=move.id, is_reversal=True, state="posted").all()
    if not mirrors and not reverts:
        return None
    if (len(mirrors) != 1 or len(reverts) != 1 or mirrors[0].amount_l1 != -orig.amount_l1
            or _day(getattr(mirrors[0], f"{kind}_date_l1")) != _day(move.date_l1)
            or _day(reverts[0].date_l1) != _day(move.date_l1)):
        raise _reject("反向收付款与反向凭证证据不完整，禁止重复冲红")
    mirror = mirrors[0]
    roots = {"original": RowRef(model.__tablename__, orig.id), "mirror": RowRef(model.__tablename__, mirror.id),
             "voucher": RowRef("account_moves", reverts[0].id)}
    if tx is not None:
        bank_mirror = db.get(models.BankTransaction, mirror.bank_transaction_id) if mirror.bank_transaction_id else None
        if (bank_mirror is None or bank_mirror.account_id != scope.account_id or bank_mirror.bank_account_id != tx.bank_account_id
                or bank_mirror.source_type != kind or bank_mirror.source_id != mirror.id
                or bank_mirror.amount_l1 != tx.amount_l1 or bank_mirror.transaction_type == tx.transaction_type
                or _day(bank_mirror.transaction_date_l1) != _day(tx.transaction_date_l1)):
            raise _reject("原次反向银行流水无法核实，不能再冲红")
        roots["bank_mirror"] = RowRef("bank_transactions", bank_mirror.id)
    elif mirror.bank_transaction_id is not None:
        raise _reject("非银行的原付款出现不明反向流水")
    return roots


def _read_prior(cmd, db, scope):
    orig, move, tx, _, _ = _original(cmd, db, scope)
    return _mirror(cmd, db, scope, orig, move, tx)


def validate_cash_reverse(cmd, db):
    from commands.impact_runtime import actual_auth_scope
    _original(cmd, db, actual_auth_scope(db, cmd.account_id, write=False))


def replay_cash_reverse(cmd, db):
    from commands.impact_runtime import actual_auth_scope
    roots = _read_prior(cmd, db, actual_auth_scope(db, cmd.account_id, write=False))
    return {"status": "reversed", "reversal_id": roots["mirror"].id, "idempotent_replay": True} if roots else None


def _source_targets(db, account_id, kind, orig):
    refs = set()
    if kind == "receipt":
        if orig.settled_entity_type == EntityType.SALE_ORDER.value:
            sale = db.get(models.SaleOrder, orig.settled_entity_id)
        elif orig.settled_entity_type == EntityType.INVOICE.value:
            sale = invoice_linked_customer_sale(db, account_id, orig.settled_entity_id)
        else: sale = None
        if sale is not None:
            if sale.account_id != account_id: raise _reject("收款原销售单属于另一账本")
            refs.add(RowRef("sale_orders", sale.id))
    elif orig.payment_type == "expense":
        ids = {a.expense_id for a in allocation_rows(db, account_id, orig.id)}
        if orig.settled_entity_type == EntityType.EXPENSE.value: ids.add(orig.settled_entity_id)
        for identity in ids:
            expense = db.get(models.Expense, identity)
            if expense is None or expense.account_id != account_id: raise _reject("付款原费用属于未知账本")
            refs.add(RowRef("expenses", expense.id))
    elif orig.payment_type == "purchase" and orig.settled_entity_type == EntityType.PURCHASE_ORDER.value:
        purchase = db.get(models.PurchaseOrder, orig.settled_entity_id)
        if purchase is None or purchase.account_id != account_id: raise _reject("付款原采购属于未知账本")
        refs.add(RowRef("purchase_orders", purchase.id))
    return refs


def reversal_settlement_permits(db, scope, move, *, voucher_slot="voucher"):
    """Plan existing exact settlement effects of an owned original voucher."""
    from engine_receivable import ReceivableEngine, RECONCILABLE_ACCOUNT_TYPES
    engine = ReceivableEngine(db)
    lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
    ids = {line.id for line in lines}
    previous = db.query(AccountPartialReconcile).filter(AccountPartialReconcile.ledger_id == scope.gl_ledger_id,
              or_(AccountPartialReconcile.debit_move_id.in_(ids), AccountPartialReconcile.credit_move_id.in_(ids))).all()
    released = set()
    for row in previous:
        released.update({row.debit_move_id, row.credit_move_id})
    permitted, accounts = {}, {}
    keys = engine.linked_key_sets_for_moves({move.id}).get(move.id) or set()
    for line in lines:
        account = db.get(LedgerAccount, line.ledger_account_id)
        if account is None or account.ledger_id != scope.gl_ledger_id: raise _reject("原凭证科目归属不明")
        if account.account_type not in RECONCILABLE_ACCOUNT_TYPES or not line.partner_id or not line.partner_type: continue
        candidates = engine.candidate_lines_for_identity(ledger_id=scope.gl_ledger_id, partner_id=line.partner_id,
            partner_type=line.partner_type, account_type=account.account_type, is_debit=not bool(line.debit_l2 > 0))
        # The original and released exact line may not be eligible until its previous
        # partial is physically undone; use the same identity and direction rules.
        candidate_rows = {row.id: row for row, _ in candidates}
        for identity in ids | released:
            target = db.get(AccountMoveLine, identity); acc = db.get(LedgerAccount, target.ledger_account_id) if target else None
            if (target is not None and acc is not None and acc.ledger_id == scope.gl_ledger_id
                    and acc.account_type == account.account_type and target.partner_id == line.partner_id
                    and target.partner_type == line.partner_type and bool(target.debit_l2 > 0) == bool(line.debit_l2 > 0)):
                candidate_rows[target.id] = target
        link_keys = engine.linked_key_sets_for_moves({r.move_id for r in candidate_rows.values()})
        for target in candidate_rows.values():
            if engine._candidate_allowed(target, link_keys, keys, bool(keys)):
                permitted[target.id] = target
                accounts.setdefault(account.id, set()).add(target.id)
    permits = []
    for partial in previous:
        permits.append(WritePermit(f"unsettle_{partial.id}", "account_partial_reconciles", Operation.DELETE, WriteRole.SETTLEMENT,
            row_refs=frozenset({RowRef("account_partial_reconciles", partial.id)}), min_count=1, max_count=1))
    for identity in released | set(permitted):
        permits.append(WritePermit(f"settlement_line_{identity}", "account_move_lines", Operation.UPDATE, WriteRole.SETTLEMENT,
            row_refs=frozenset({RowRef("account_move_lines", identity)}), fields=frozenset({"amount_residual_l2", "reconciled"}), max_count=2))
    for identity in permitted:
        permits.append(WritePermit(f"settle_new_{identity}", "account_partial_reconciles", Operation.INSERT, WriteRole.SETTLEMENT,
            relation_refs=frozenset({RowRef("account_move_lines", identity)}), relation_slots=(voucher_slot,), max_count=1))
    for account_id, identities in accounts.items():
        permits.append(WritePermit(f"settle_new_line_{account_id}", "account_move_lines", Operation.UPDATE, WriteRole.SETTLEMENT,
            relation_refs=frozenset({RowRef("ledger_accounts", account_id)}), relation_slots=(voucher_slot,),
            expected_attrs=(("is_new_voucher_line", True),), fields=frozenset({"amount_residual_l2", "reconciled"}), max_count=len(identities)))
    return permits


def _resolve(cmd, db, scope):
    model, kind, identity, _ = _kind(cmd); orig, move, tx, advance, day = _original(cmd, db, scope)
    roots = _mirror(cmd, db, scope, orig, move, tx)
    if roots:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.REVERSAL, frozenset({day}), (), frozenset(roots), proven_replay_refs=tuple(roots.items()), source_refs=frozenset({roots["original"]}))
    root = RowRef(model.__tablename__, identity)
    slots = {"original", "mirror", "voucher"}
    permits = [WritePermit("mirror", root.table, Operation.INSERT, WriteRole.FACT,
        result_slot="mirror", relation_slots=("original",), relation_refs=frozenset({root}), expected_attrs=(("amount_l1", -orig.amount_l1),), min_count=1, max_count=1),
        WritePermit("mirror_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT, relation_slots=("mirror",),
        expected_attrs=(("entity_type", root.table),), min_count=1, max_count=2),
        WritePermit("reverse_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT, relation_slots=("original",),
        expected_attrs=(("entity_type", kind), ("operation", "reverse")), min_count=1, max_count=1)]
    if tx:
        slots.add("bank_mirror"); bank = RowRef("bank_accounts", tx.bank_account_id)
        permits.extend((WritePermit("bank_mirror", "bank_transactions", Operation.INSERT, WriteRole.FACT, result_slot="bank_mirror",
            relation_slots=("mirror",), relation_refs=frozenset({bank}), min_count=1, max_count=1),
            WritePermit("mirror_bank_bind", root.table, Operation.UPDATE, WriteRole.FACT, row_slot="mirror",
            relation_slots=("bank_mirror",), fields=frozenset({"bank_transaction_id"}), min_count=1, max_count=1),
            WritePermit("bank_balance", bank.table, Operation.UPDATE, WriteRole.DERIVED, row_refs=frozenset({bank}),
            relation_slots=("bank_mirror",), fields=frozenset({"balance_l4"}), min_count=1, max_count=1)))
    if advance and not advance.is_reversed:
        permits.append(WritePermit("reverse_advance", "personal_advances", Operation.UPDATE, WriteRole.FACT,
            row_refs=frozenset({RowRef("personal_advances", advance.id)}), relation_slots=("original",),
            fields=frozenset({"is_reversed", "reversed_at"}), expected_attrs=(("is_reversed", True),), min_count=1, max_count=1))
    if kind == "payment":
        for allocation in allocation_rows(db, scope.account_id, orig.id):
            permits.append(WritePermit(f"mirror_allocation_{allocation.id}", "expense_payment_allocations", Operation.INSERT, WriteRole.FACT,
                relation_refs=frozenset({RowRef("expenses", allocation.expense_id), RowRef("expense_payment_allocations", allocation.id)}),
                relation_slots=("mirror",), expected_attrs=(("amount_l1", -allocation.amount_l1),), min_count=1, max_count=1))
    for ref in _source_targets(db, scope.account_id, kind, orig):
        fields = frozenset({"payment_status", "payment_id"}) if ref.table == "expenses" else frozenset({"payment_status"})
        permits.extend((WritePermit(f"settled_status_{ref.table}_{ref.id}", ref.table, Operation.UPDATE, WriteRole.SETTLEMENT,
            row_refs=frozenset({ref}), fields=fields, relation_slots=("mirror",), max_count=len(fields)),
            WritePermit(f"settled_audit_{ref.table}_{ref.id}", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
             relation_refs=frozenset({ref}), expected_attrs=(("entity_type", ref.table),), max_count=len(fields))))
    permits.extend(_bank_journal_permits(db, scope, day, original=move, source_type=kind, source_slot="original"))
    permits.extend(reversal_settlement_permits(db, scope, move))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.REVERSAL, frozenset({day}), tuple(permits), frozenset(slots), source_refs=frozenset({root}))


def _result(cmd, db, result, scope):
    orig, move, tx, _, _ = _original(cmd, db, scope)
    roots = _mirror(cmd, db, scope, orig, move, tx)
    if not roots or roots["mirror"].id != result["reversal_id"]: raise _reject("反向回执与实际原次结果不一致")
    return tuple(ResultProof(slot, ref, scope, True) for slot, ref in roots.items())


def observe_reversal_settlement(db, records, scope, move, reversal_move):
    """Observe actual owned partial and line changes, not reported reconciliation totals."""
    writes, failures, settled_lines = [], [], set()
    voucher = RowRef("account_moves", reversal_move.id)
    day = _day(reversal_move.date_l1)
    for rec in records:
        if rec.get("table") != "account_partial_reconciles": continue
        op, identity = rec.get("operation"), rec.get("row_id")
        if type(identity) is not int or identity <= 0 or op not in ("insert", "delete"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles")); continue
        facts = rec["after"] if op == "insert" else rec["before"]
        lines = [db.get(AccountMoveLine, facts.get(key)) for key in ("debit_move_id", "credit_move_id")]
        pivot = reversal_move.id if op == "insert" else move.id
        if (facts.get("ledger_id") != scope.gl_ledger_id or not all(lines) or sum(line.move_id == pivot for line in lines) != 1
                or any(db.get(AccountMove,line.move_id).ledger_id != scope.gl_ledger_id for line in lines)):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_partial_reconciles")); continue
        settled_lines.update(line.id for line in lines)
        counterpart = next(line for line in lines if line.move_id != pivot)
        writes.append(ObservedWrite("account_partial_reconciles", RowRef("account_partial_reconciles", identity), Operation(op), WriteRole.SETTLEMENT,
                      scope, frozenset({day}), rec["changed_fields"], frozenset({voucher, RowRef("account_move_lines", counterpart.id)})))
    for rec in records:
        if rec.get("table") != "account_move_lines" or rec.get("operation") != "update":
            continue
        identity = rec.get("row_id")
        line = db.get(AccountMoveLine, identity) if type(identity) is int else None
        if identity not in settled_lines or line is None:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", "account_move_lines"))
            continue
        writes.append(ObservedWrite("account_move_lines", RowRef("account_move_lines", identity), Operation.UPDATE,
            WriteRole.SETTLEMENT, scope, frozenset({day}), rec["changed_fields"],
            frozenset({voucher, RowRef("ledger_accounts", line.ledger_account_id)}),
            attributes=(("is_new_voucher_line", line.move_id == reversal_move.id),)))
    return tuple(writes), tuple(failures), frozenset(settled_lines)


def _observe(db, records, scope):
    # Identify the original from the actual same-frame posted reversal, not the command payload.
    if not records: return (), ()
    original_moves = [db.get(AccountMove,r["row_id"]) for r in records if r.get("table") == "account_moves" and r.get("operation") == "insert"]
    if len(original_moves) != 1 or original_moves[0] is None or not original_moves[0].is_reversal:
        return (), (ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", detail="reverse voucher missing"),)
    reversal_move = original_moves[0]; kind = reversal_move.source_type
    model = models.Receipt if kind == "receipt" else models.Payment
    if kind not in (EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        return (), (ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", detail="reverse source unknown"),)
    # Read actual original source using the genuine authorized scope, without
    # instantiating a new command or accepting a caller-supplied identity.
    label = "收款" if kind == "receipt" else "付款"
    orig, move, tx, advance, day = _original_source(db, scope, model, kind, reversal_move.source_id, label)
    roots = _mirror_source(db, scope, orig, move, tx, model, kind, label)
    if not roots: return (), (ImpactViolation("UNOBSERVED_WRITE", detail="actual reversal mirror missing"),)
    source, mirror = roots["original"], roots["mirror"]
    own_tables = {model.__tablename__, "bank_transactions", "bank_accounts", "personal_advances", "expenses", "purchase_orders", "sale_orders",
                  "expense_payment_allocations", "audit_logs", "account_partial_reconciles"}
    journal = tuple(r for r in records if r.get("table") not in own_tables and not (r.get("table") == "account_move_lines" and r.get("operation") == "update"))
    writes, failures = map(list, observe_bank_posting(db, journal, scope, source_models={kind:(model,model.__tablename__)}, audit_targets={kind:model.__tablename__}))
    targets = _source_targets(db, scope.account_id, kind, orig)
    settlement_writes, settlement_errors, _ = observe_reversal_settlement(db, records, scope, move, reversal_move)
    writes.extend(settlement_writes)
    failures.extend(settlement_errors)
    for rec in records:
        table, op, identity = rec.get("table"),rec.get("operation"),rec.get("row_id")
        if table == "account_partial_reconciles" or (table == "account_move_lines" and op == "update") or rec in journal: continue
        if type(identity) is not int or identity <= 0 or op not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        row = RowRef(table,identity); facts, before = rec.get("after",{}),rec.get("before",{})
        if table != "account_move_lines" and (facts.get("account_id") != scope.account_id or (op == "update" and before.get("account_id") != scope.account_id)):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table,row)); continue
        role, related, attrs, actual_day = WriteRole.FACT, set(), (), day
        if row == mirror:
            related.add(source); attrs = (("amount_l1", facts.get("amount_l1")),)
            if op == "update" and roots.get("bank_mirror") and facts.get("bank_transaction_id") == roots["bank_mirror"].id: related.add(roots["bank_mirror"])
            actual_day = _day(facts[f"{kind}_date_l1"])
        elif row == roots.get("bank_mirror"):
            related.update({mirror, RowRef("bank_accounts",tx.bank_account_id)}); actual_day = _day(facts["transaction_date_l1"])
        elif tx and table == "bank_accounts" and identity == tx.bank_account_id:
            role = WriteRole.DERIVED; related.add(roots["bank_mirror"])
        elif advance and table == "personal_advances" and identity == advance.id:
            related.add(source); attrs = (("is_reversed", facts.get("is_reversed")),)
        elif table == "expense_payment_allocations" and facts.get("payment_id") == mirror.id:
            prior = [a for a in allocation_rows(db,scope.account_id,orig.id) if a.expense_id == facts.get("expense_id")]
            if len(prior) != 1:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row)); continue
            related.update({mirror, RowRef("expenses",prior[0].expense_id), RowRef(table,prior[0].id)}); attrs = (("amount_l1",facts.get("amount_l1")),)
        elif row in targets:
            role = WriteRole.SETTLEMENT; related.add(mirror)
        elif table == "audit_logs" and facts.get("entity_type") in (model.__tablename__, "expenses", "purchase_orders", "sale_orders"):
            role = WriteRole.AUDIT; related.add(RowRef(facts["entity_type"], facts["entity_id"])); attrs = (("entity_type", facts["entity_type"]),)
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row)); continue
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,frozenset() if role is WriteRole.AUDIT else frozenset({actual_day}), rec["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes), tuple(failures)


CASH_REVERSE_IMPACT = ImpactDecl(_resolve, _result, _observe, read_prior=lambda cmd, db, scope: _read_prior(cmd,db,scope) is not None)
