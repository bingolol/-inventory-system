"""Payment effects from canonical journal inputs and persisted source relations."""
from datetime import datetime

import models
from commands.impact_bank import _bank_journal_permits, _day, observe_bank_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from commands.impact_posting_settlement import posting_settlement_permits, observe_posting_settlement
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType


def _invalid(detail):
    return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": detail})


def _source_refs(db, account_id, kind, identity, tax_type, tax_period, declaration_id):
    if kind == EntityType.TAX_PAYABLE.value:
        from models_finance import VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration
        model = {"vat": VATDeclaration, "surcharge": SurchargeDeclaration, "income_tax": IncomeTaxDeclaration}.get(tax_type)
        row = db.get(model, declaration_id) if model and declaration_id else None
        if row is None or row.account_id != account_id or row.period != tax_period:
            raise _invalid("付款申报版本的同账本、税种和属期归属无法核实")
        return {RowRef(model.__tablename__, row.id)}
    model = {"expense": models.Expense, "purchase_order": models.PurchaseOrder,
             "fixed_asset": models.FixedAsset}.get(kind)
    row = db.get(model, identity) if model and type(identity) is int and identity > 0 else None
    if row is None or row.account_id != account_id:
        raise _invalid("付款原始核销对象未在授权账本查得，不能按编号猜测")
    return {RowRef(model.__tablename__, row.id)}


def _roots(db, scope, payment_id):
    from services.personal_advance_link import get_linked_advance
    payment = db.get(models.Payment, payment_id)
    if payment is None or payment.account_id != scope.account_id or payment.amount_l1 <= 0:
        raise _invalid("原付款回执未核实")
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    moves = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id, source_type=EntityType.PAYMENT.value,
            source_id=payment.id, is_reversal=False, state="posted").all()
    if len(moves) != 1 or _day(moves[0].date_l1) != _day(payment.payment_date_l1):
        raise _invalid("付款原凭证的来源、日期或状态不唯一")
    roots = {"payment": RowRef("payments", payment.id), "voucher": RowRef("account_moves", moves[0].id)}
    if payment.payment_method == "company":
        tx = db.get(models.BankTransaction, payment.bank_transaction_id) if payment.bank_transaction_id else None
        if (tx is None or tx.account_id != scope.account_id or tx.bank_account_id != payment.bank_account_id
                or tx.source_type != EntityType.PAYMENT.value or tx.source_id != payment.id or tx.transaction_type != "outflow"
                or tx.amount_l1 != payment.amount_l1 or _day(tx.transaction_date_l1) != _day(payment.payment_date_l1)):
            raise _invalid("付款原银行流水与手持原单不一致")
        roots["bank_transaction"] = RowRef("bank_transactions", tx.id)
    elif payment.payment_method == "private_advance":
        advance = get_linked_advance(db, scope.account_id, payment.id)
        if (advance is None or advance.amount_l2 != payment.amount_l1 or payment.bank_transaction_id is not None
                or payment.bank_account_id is not None or _day(advance.advance_date_l1) != _day(payment.payment_date_l1)):
            raise _invalid("付款关联个人垫付原事实不完整")
        roots["advance"] = RowRef("personal_advances", advance.id)
    else:
        raise _invalid("付款资金来源未核实")
    return payment, roots


def _settlement_permits(db, scope, journal, keys):
    return posting_settlement_permits(db, scope, EntityType.PAYMENT, journal, keys)


def _resolve(cmd, db, scope):
    from commands.cash_commands import payment_journal_facts, prepare_payment
    prior = cmd.replay_if_already_applied(db)
    if prior is not None:
        payment, roots = _roots(db, scope, prior["entity_id"])
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({_day(payment.payment_date_l1)}), (),
                          frozenset(roots), proven_replay_refs=tuple(roots.items()))
    data = cmd.data
    prepared = prepare_payment(db, scope.account_id, data, verify_ai_funding=cmd.operator == "ai" and cmd.verify_ai_funding)
    journal, _, _ = payment_journal_facts(db, scope.account_id, data, prepared)
    sources = _source_refs(db, scope.account_id, data.related_entity_type, data.related_entity_id,
                           data.tax_type, data.tax_period, prepared["tax_declaration_id"])
    allocation_plan = prepared["allocation_plan"] or []
    sources.update(RowRef("expenses", expense.id) for expense, _ in allocation_plan)
    day = _day(data.payment_date)
    bank_id = prepared["bank_account_id"]
    funding = "advance" if prepared["private_advance"] else "bank_transaction"
    slots = frozenset({EntityType.PAYMENT.value, "voucher", funding})
    bank_ref = RowRef("bank_accounts", bank_id) if bank_id else None
    if bank_ref:
        sources.add(bank_ref)
    expected = (("amount_l1", data.amount), ("payment_method", data.payment_method),
                ("tax_declaration_id", prepared["tax_declaration_id"]))
    permits = [WritePermit(EntityType.PAYMENT.value, "payments", Operation.INSERT, WriteRole.FACT, result_slot="payment",
                relation_refs=frozenset(sources), expected_attrs=expected, min_count=1, max_count=1),
               WritePermit("payment_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                relation_slots=(EntityType.PAYMENT.value,), expected_attrs=(("entity_type", EntityType.PAYMENT.value), ("operation", "create")), min_count=1, max_count=1),
               WritePermit("payment_snapshot_audit", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                relation_slots=(EntityType.PAYMENT.value,), expected_attrs=(("entity_type", "payments"),), min_count=1, max_count=2)]
    if bank_ref:
        permits.extend((WritePermit("bind_bank", "payments", Operation.UPDATE, WriteRole.FACT,
            row_slot="payment", relation_slots=("bank_transaction",), fields=frozenset({"bank_transaction_id", "source_type", "source_id"}), min_count=1, max_count=1),
            WritePermit("bank_fact", "bank_transactions", Operation.INSERT, WriteRole.FACT, result_slot="bank_transaction",
                        relation_refs=frozenset({bank_ref}), relation_slots=(EntityType.PAYMENT.value,), min_count=1, max_count=1),
            WritePermit("bank_balance", bank_ref.table, Operation.UPDATE, WriteRole.DERIVED, row_refs=frozenset({bank_ref}),
                       relation_slots=("bank_transaction",), fields=frozenset({"balance_l4"}), min_count=1, max_count=1)))
    else:
        permits.append(WritePermit("advance_fact", "personal_advances", Operation.INSERT, WriteRole.FACT,
                       result_slot="advance", relation_slots=(EntityType.PAYMENT.value,), expected_attrs=(("amount_l2", data.amount),
                       ("advancer_name", prepared["advancer_name"])), min_count=1, max_count=1))
        period = str(datetime.now().year)
        seq = db.query(models.DocumentSequence).filter_by(account_id=scope.account_id, doc_type="PA", period_key=period).one_or_none()
        permits.append(WritePermit("advance_sequence", "document_sequences", Operation.UPDATE if seq else Operation.INSERT,
                      WriteRole.DERIVED, row_refs=frozenset({RowRef("document_sequences", seq.id)}) if seq else frozenset(),
                      relation_slots=("advance",), fields=frozenset({"last_number", "updated_at"}),
                      expected_attrs=(("doc_type", "PA"), ("period_key", period)), min_count=1, max_count=1))
    for expense, amount in allocation_plan:
        permits.append(WritePermit(f"allocation_{expense.id}", "expense_payment_allocations", Operation.INSERT, WriteRole.FACT,
                       relation_refs=frozenset({RowRef("expenses", expense.id)}), relation_slots=(EntityType.PAYMENT.value,),
                       expected_attrs=(("amount_l1", amount),), min_count=1, max_count=1))
    keys = {(data.related_entity_type, data.related_entity_id)}
    for ref in sources:
        if ref.table == "expenses" and data.payment_type == "expense" or ref.table == "purchase_orders" and data.payment_type == "purchase":
            status_fields = {"payment_status", "payment_id"} if ref.table == "expenses" else {"payment_status"}
            keys.add((EntityType.EXPENSE.value if ref.table == "expenses" else EntityType.PURCHASE_ORDER.value, ref.id))
            permits.extend((WritePermit(f"payable_status_{ref.table}_{ref.id}", ref.table, Operation.UPDATE, WriteRole.SETTLEMENT,
                row_refs=frozenset({ref}), relation_slots=(EntityType.PAYMENT.value,), fields=frozenset(status_fields), max_count=len(status_fields)),
                WritePermit(f"payable_audit_{ref.table}_{ref.id}", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                relation_refs=frozenset({ref}), expected_attrs=(("entity_type", ref.table),), max_count=1)))
    permits.extend(_bank_journal_permits(db, scope, day, financial_type=EntityType.PAYMENT, source_type=EntityType.PAYMENT.value,
                                         source_slot="payment", source_payload=journal))
    permits.extend(_settlement_permits(db, scope, journal, keys))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), tuple(permits), slots)


def _result(cmd, db, result, scope):
    _, roots = _roots(db, scope, result["entity_id"])
    return tuple(ResultProof(slot, ref, scope, True) for slot, ref in roots.items())


def _observe(db, records, scope):
    own_tables = {"payments", "bank_transactions", "bank_accounts", "personal_advances", "document_sequences",
                  "expenses", "purchase_orders", "expense_payment_allocations", "audit_logs", "account_partial_reconciles"}
    journal_records = tuple(r for r in records if r.get("table") not in own_tables
                     and not (r.get("table") == "account_move_lines" and r.get("operation") == "update"))
    writes, failures = map(list, observe_bank_posting(db, journal_records, scope,
        source_models={"payment": (models.Payment, "payments")}, audit_targets={"payment": "payments"}))
    ids = [r["row_id"] for r in records if r.get("table") == "payments" and r.get("operation") == "insert"]
    if not ids and not records:
        return (), ()
    if len(ids) != 1:
        return tuple(writes), (*failures, ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", detail="payment root not unique"))
    payment, roots = _roots(db, scope, ids[0]); root, voucher = roots["payment"], roots["voucher"]
    move = db.get(AccountMove, voucher.id); day = _day(payment.payment_date_l1)
    sources = _source_refs(db, scope.account_id, payment.settled_entity_type, payment.settled_entity_id,
                           payment.tax_type, payment.tax_period, payment.tax_declaration_id)
    allocations = db.query(models.ExpensePaymentAllocation).filter_by(account_id=scope.account_id, payment_id=payment.id).all()
    sources.update(RowRef("expenses", a.expense_id) for a in allocations)
    bank_ref = RowRef("bank_accounts", payment.bank_account_id) if payment.bank_account_id else None
    if bank_ref: sources.add(bank_ref)
    settlement_writes, settlement_failures, _ = observe_posting_settlement(db, records, scope, move)
    writes.extend(settlement_writes); failures.extend(settlement_failures)
    for rec in records:
        table, op, rowid = rec.get("table"), rec.get("operation"), rec.get("row_id")
        if table == "account_partial_reconciles" or (table=="account_move_lines" and op=="update"): continue
        if rec in journal_records: continue
        if type(rowid) is not int or rowid <= 0 or op not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        row = RowRef(table, rowid); before, facts = rec.get("before", {}), rec.get("after", {})
        if table != "account_move_lines" and (facts.get("account_id") != scope.account_id or (op == "update" and before.get("account_id") != scope.account_id)):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        related, attrs, role, actual_day = set(), (), WriteRole.FACT, day
        if table == "payments" and row == root:
            related |= sources
            attrs = tuple((k, facts.get(k)) for k in ("amount_l1", "payment_method", "tax_declaration_id"))
            if op == "update" and roots.get("bank_transaction") and facts.get("bank_transaction_id") == roots["bank_transaction"].id:
                related.add(roots["bank_transaction"])
            actual_day = _day(facts["payment_date_l1"])
        elif table == "bank_transactions" and row == roots.get("bank_transaction"):
            related.update({root, bank_ref}); actual_day = _day(facts["transaction_date_l1"])
        elif table == "bank_accounts" and row == bank_ref:
            role = WriteRole.DERIVED; related.add(roots["bank_transaction"])
        elif table == "personal_advances" and row == roots.get("advance"):
            related.add(root); attrs = (("amount_l2", facts.get("amount_l2")), ("advancer_name", db.get(models.PersonalAdvance, row.id).advancer_name))
            actual_day = _day(facts["advance_date_l1"])
        elif table == "document_sequences" and "advance" in roots:
            advance = db.get(models.PersonalAdvance, roots["advance"].id)
            if advance.advance_no != f"PA-{facts.get('period_key')}-{facts.get('last_number', 0):04d}":
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            role = WriteRole.DERIVED; related.add(roots["advance"]); attrs = (("doc_type", facts.get("doc_type")), ("period_key", facts.get("period_key")))
        elif table == "expense_payment_allocations" and facts.get("payment_id") == payment.id:
            ref = RowRef("expenses", facts["expense_id"])
            related.update({root, ref}); attrs = (("amount_l1", facts.get("amount_l1")),)
        elif table in ("expenses", "purchase_orders") and row in sources:
            role = WriteRole.SETTLEMENT; related.add(root)
        elif table == "audit_logs" and facts.get("entity_type") in ("payments", "expenses", "purchase_orders"):
            role = WriteRole.AUDIT; related.add(RowRef(facts["entity_type"], facts["entity_id"])); attrs = (("entity_type", facts["entity_type"]),)
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
        dates = frozenset() if role is WriteRole.AUDIT else frozenset({actual_day})
        writes.append(ObservedWrite(table, row, Operation(op), role, scope, dates, rec["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes), tuple(failures)


PAYMENT_IMPACT = ImpactDecl(_resolve, _result, _observe, read_prior=lambda cmd, db, scope: cmd.replay_if_already_applied(db) is not None)
