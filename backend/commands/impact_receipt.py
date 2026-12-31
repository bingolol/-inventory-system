"""One actual receipt, bank fact, journal, source status and eligible settlement.

The current receipt date controls actual new accounting/settlement effects.
An older original sale/invoice is an explicit verified read reference; its
posted amount/date may not be rewritten to collect an outstanding balance.
"""
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_bank import _bank_journal_permits, _day, observe_bank_posting
from commands.impact_runtime import verify_gl_ownership
from errors import BusinessError, ErrorCode
from operation_result import EntityType


def _receipt_result_rows(db, scope, receipt_id):
    from models import Receipt, BankTransaction
    from models_finance import AccountMove

    receipt = db.query(Receipt).filter_by(account_id=scope.account_id, id=receipt_id).first()
    if receipt is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "收款原次回执无法核实"})
    tx = db.query(BankTransaction).filter_by(account_id=scope.account_id, id=receipt.bank_transaction_id).first()
    if tx is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "收款原次缺实际到账流水"})
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    moves = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,
        source_type=EntityType.RECEIPT.value, source_id=receipt.id, state="posted", is_reversal=False).all()
    if len(moves) != 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "收款原次实际凭证未唯一核实"})
    return receipt, tx, moves[0]


def _receipt_source_refs(db, cmd, scope, sale):
    from models import Invoice, Customer

    kind, identity = cmd.data.related_entity_type, cmd.data.related_entity_id
    refs = set()
    if kind == EntityType.SALE_ORDER.value and sale is not None:
        refs.add(RowRef("sale_orders", sale.id))
    elif kind == EntityType.INVOICE.value:
        invoice = db.query(Invoice).filter_by(account_id=scope.account_id, id=identity).first()
        if invoice is None or sale is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "发票/销售原单归属无法核实"})
        refs.update((RowRef("invoices", invoice.id), RowRef("sale_orders", sale.id)))
    elif kind == "other" and identity in (0, None):
        # Explicit unapplied cash receipt; there is no invented original order.
        pass
    else:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "收款核销对象没有唯一可证的业务来源"})
    if sale is not None and sale.customer_id is not None:
        if db.query(Customer.id).filter_by(account_id=scope.account_id,id=sale.customer_id).first() is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "销售单客户与授权账本归属不一致"})
    return frozenset(refs)


def _receipt_reconciliation_permits(db, scope, sale, cmd):
    if sale is None or sale.customer_id is None:
        return ()
    from account_codes import ACCOUNTS_RECEIVABLE
    from engine_receivable import ReceivableEngine
    from models_finance import LedgerAccount

    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    ar = db.query(LedgerAccount).filter_by(ledger_id=scope.gl_ledger_id, code=ACCOUNTS_RECEIVABLE).one_or_none()
    if ar is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "应收科目归属未核实"})
    engine = ReceivableEngine(db)
    keys = {(EntityType.SALE_ORDER.value, sale.id)}
    if cmd.data.related_entity_type == EntityType.INVOICE.value:
        keys.add((EntityType.INVOICE.value, cmd.data.related_entity_id))
    candidates = engine.candidate_lines_for_identity(
        ledger_id=scope.gl_ledger_id, partner_id=sale.customer_id, partner_type="customer",
        account_type=ar.account_type, is_debit=False,
    )
    link_keys = engine.linked_key_sets_for_moves({line.move_id for line, _ in candidates})
    candidates = [line for line, _ in candidates if engine._candidate_allowed(line, link_keys, keys, True)]
    permits = []
    for line in candidates:
        ref = RowRef("account_move_lines", line.id)
        permits.extend((
            WritePermit(f"settlement_{line.id}", "account_move_lines", Operation.UPDATE, WriteRole.SETTLEMENT,
                        row_refs=frozenset({ref}), relation_slots=("voucher",),
                        fields=frozenset({"reconciled", "amount_residual_l2"}), max_count=1),
            WritePermit(f"allocation_{line.id}", "account_partial_reconciles", Operation.INSERT, WriteRole.SETTLEMENT,
                        relation_refs=frozenset({ref}), relation_slots=("voucher",), max_count=1),
        ))
    if candidates:
        permits.append(WritePermit(
            "receipt_line_settlement", "account_move_lines", Operation.UPDATE, WriteRole.SETTLEMENT,
            relation_refs=frozenset({RowRef("ledger_accounts", ar.id)}), relation_slots=("voucher",),
            expected_attrs=(("is_new_voucher_line", True),),
            fields=frozenset({"reconciled", "amount_residual_l2"}), max_count=len(candidates),
        ))
    return tuple(permits)


def _resolve_receipt(cmd, db, scope: LedgerScope):
    from commands.cash_commands import prepare_receipt

    prior = cmd.replay_if_already_applied(db)  # existing receipt replay is a read-only result lookup
    slots = frozenset({EntityType.RECEIPT.value, "bank_transaction", "voucher"})
    if prior is not None:
        receipt, tx, move = _receipt_result_rows(db, scope, prior["entity_id"])
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING,
                          frozenset({_day(receipt.receipt_date_l1)}), (), slots,
                          proven_replay_refs=((EntityType.RECEIPT.value, RowRef("receipts", receipt.id)),
                                              ("bank_transaction", RowRef("bank_transactions", tx.id)),
                                              ("voucher", RowRef("account_moves", move.id))))
    data = cmd.data
    sale = prepare_receipt(db, scope.account_id, data)
    sources = _receipt_source_refs(db, cmd, scope, sale)
    day = _day(data.receipt_date)
    bank_ref = RowRef("bank_accounts", data.bank_account_id)
    permits = [
        WritePermit(EntityType.RECEIPT.value, "receipts", Operation.INSERT, WriteRole.FACT,
                    result_slot="receipt", relation_refs=sources | {bank_ref},
                    min_count=1, max_count=1),
        WritePermit("bind_bank", "receipts", Operation.UPDATE, WriteRole.FACT,
                    row_slot="receipt", relation_slots=("bank_transaction",),
                    fields=frozenset({"bank_transaction_id", "source_type", "source_id"}),
                    min_count=1, max_count=1),
        WritePermit("bank_fact", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                    result_slot="bank_transaction", relation_refs=frozenset({bank_ref}),
                    relation_slots=(EntityType.RECEIPT.value,), min_count=1, max_count=1),
        WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                    row_refs=frozenset({bank_ref}), relation_slots=("bank_transaction",),
                    fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        WritePermit("receipt_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=(EntityType.RECEIPT.value,), expected_attrs=(("entity_type", EntityType.RECEIPT.value), ("operation", "create")),
                    min_count=1, max_count=1),
        WritePermit("receipt_snapshot_audit", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=(EntityType.RECEIPT.value,), expected_attrs=(("entity_type", "receipts"),),
                    min_count=1, max_count=2),
    ]
    if sale is not None:
        sale_ref = RowRef("sale_orders", sale.id)
        permits.extend((
            WritePermit("sale_payment_status", "sale_orders", Operation.UPDATE, WriteRole.SETTLEMENT,
                        row_refs=frozenset({sale_ref}), relation_slots=(EntityType.RECEIPT.value,),
                        fields=frozenset({"payment_status"}), max_count=1),
            WritePermit("sale_snapshot_audit", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                        relation_refs=frozenset({sale_ref}), expected_attrs=(("entity_type", "sale_orders"),), max_count=1),
        ))
    permits.extend(_bank_journal_permits(
        db, scope, day, financial_type=EntityType.RECEIPT,
        source_type=EntityType.RECEIPT.value, source_slot="receipt",
        source_payload={"amount": data.amount, "partner_id": sale.customer_id if sale else None,
                        "bank_account_id": data.bank_account_id},
    ))
    permits.extend(_receipt_reconciliation_permits(db, scope, sale, cmd))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), tuple(permits), slots)


def _read_receipt(cmd, db, result, scope: LedgerScope):
    receipt, tx, move = _receipt_result_rows(db, scope, result["entity_id"])
    # The already-verified exact replay matcher supports historical timezone
    # key families. For current new/replay results, durable current owner and
    # actual bank/GL chain must still be proven independently.
    exact = (receipt.source_type == EntityType.BANK_ENTRY.value and receipt.source_id == tx.id
             and tx.source_type == EntityType.RECEIPT.value and tx.source_id == receipt.id
             and tx.bank_account_id == receipt.bank_account_id == cmd.data.bank_account_id
             and tx.transaction_type == "inflow" and tx.amount_l1 == receipt.amount_l1 == cmd.data.amount
             and _day(tx.transaction_date_l1) == _day(receipt.receipt_date_l1)
             and receipt.settled_entity_type == cmd.data.related_entity_type
             and receipt.settled_entity_id == cmd.data.related_entity_id)
    return (ResultProof(EntityType.RECEIPT.value, RowRef("receipts", receipt.id), scope, exact),
            ResultProof("bank_transaction", RowRef("bank_transactions", tx.id), scope, exact),
            ResultProof("voucher", RowRef("account_moves", move.id), scope,
                        move.date_l1 == _day(receipt.receipt_date_l1) and move.move_type == EntityType.RECEIPT.value))


def observe_receipt(db, records, scope: LedgerScope):
    from models import Receipt, BankTransaction, SaleOrder, Invoice
    from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
    from services.receivable_status import invoice_linked_customer_sale

    own_tables = {"receipts", "bank_transactions", "bank_accounts", "sale_orders",
                  "account_partial_reconciles", "audit_logs"}
    journal = tuple(r for r in records if r.get("table") not in own_tables
                    and not (r.get("table") == "account_move_lines" and r.get("operation") == "update"))
    actual, unknown = observe_bank_posting(db, journal, scope,
        source_models={"receipt": (Receipt, "receipts")}, audit_targets={"receipt": "receipts"})
    writes, failures = list(actual), list(unknown)
    roots = [db.get(Receipt, r["row_id"]) for r in records
             if r.get("table") == "receipts" and r.get("operation") == "insert"]
    if not roots:
        # Exact prior receipt replay may have no financial effects.
        if any(r.get("table") in own_tables for r in records):
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", detail="receipt root missing"))
        return tuple(writes), tuple(failures)
    if len(roots) != 1 or roots[0] is None:
        failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", detail="receipt root not unique"))
        return tuple(writes), tuple(failures)
    receipt = roots[0]
    if receipt.account_id != scope.account_id:
        return tuple(writes), (*failures, ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "receipts"))
    tx = db.get(BankTransaction, receipt.bank_transaction_id) if receipt.bank_transaction_id else None
    if tx is None or tx.account_id != scope.account_id or tx.source_type != EntityType.RECEIPT.value or tx.source_id != receipt.id:
        return tuple(writes), (*failures, ImpactViolation("UNOBSERVED_WRITE", detail="actual bank link not verified"))
    receipt_ref, tx_ref, bank_ref = RowRef("receipts", receipt.id), RowRef("bank_transactions", tx.id), RowRef("bank_accounts", tx.bank_account_id)
    day = _day(receipt.receipt_date_l1)
    source_refs = set()
    sale = None
    if receipt.settled_entity_type == EntityType.SALE_ORDER.value:
        sale = db.get(SaleOrder, receipt.settled_entity_id)
    elif receipt.settled_entity_type == EntityType.INVOICE.value:
        invoice = db.get(Invoice, receipt.settled_entity_id)
        if invoice is not None and invoice.account_id == scope.account_id:
            source_refs.add(RowRef("invoices", invoice.id))
            sale = invoice_linked_customer_sale(db, scope.account_id, invoice.id)
    if sale is not None and sale.account_id == scope.account_id:
        source_refs.add(RowRef("sale_orders", sale.id))
    moves = [db.get(AccountMove, r["row_id"]) for r in journal
             if r.get("table") == "account_moves" and r.get("operation") == "insert"]
    if len(moves) != 1 or moves[0] is None:
        return tuple(writes), (*failures, ImpactViolation("UNOBSERVED_WRITE", detail="actual receipt voucher missing"))
    move = moves[0]
    verify_gl_ownership(db, scope, move.ledger_id)
    voucher = RowRef("account_moves", move.id)
    allocations = {}
    for record in records:
        if record.get("table") != "account_partial_reconciles" or record.get("operation") != "insert":
            continue
        row = db.get(AccountPartialReconcile, record["row_id"])
        if row is None or row.ledger_id != scope.gl_ledger_id:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_partial_reconciles")); continue
        debit, credit = db.get(AccountMoveLine, row.debit_move_id), db.get(AccountMoveLine, row.credit_move_id)
        if debit is None or credit is None or sum(line.move_id == move.id for line in (debit, credit)) != 1:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles")); continue
        for line in (debit, credit):
            parent = db.get(AccountMove, line.move_id)
            account = db.get(LedgerAccount, line.ledger_account_id)
            if parent is None or account is None or parent.ledger_id != scope.gl_ledger_id or account.ledger_id != scope.gl_ledger_id:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_move_lines"))
            allocations.setdefault(line.id, set()).add(row.id)
        actual_target = debit if debit.move_id != move.id else credit
        writes.append(ObservedWrite("account_partial_reconciles", RowRef("account_partial_reconciles", row.id),
            Operation.INSERT, WriteRole.SETTLEMENT, scope, frozenset({_day(move.date_l1)}),
            record["changed_fields"], frozenset({voucher, RowRef("account_move_lines", actual_target.id)})))
    for record in records:
        table, operation, identity = record.get("table"), record.get("operation"), record.get("row_id")
        if table == "account_partial_reconciles":
            if operation != "insert":
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table))
            continue
        if table not in own_tables and not (table == "account_move_lines" and operation == "update"):
            continue
        if type(identity) is not int or identity <= 0 or operation not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        row = RowRef(table, identity)
        before, facts = record.get("before", {}), record.get("after", {})
        role, related, attrs, actual_day = WriteRole.FACT, frozenset(), (), day
        if table in ("receipts", "bank_transactions", "bank_accounts", "sale_orders", "audit_logs"):
            if facts.get("account_id") != scope.account_id or (operation == "update" and before.get("account_id") != scope.account_id):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        if table == "receipts" and identity == receipt.id:
            related = source_refs | {bank_ref} if operation == "insert" else frozenset({tx_ref})
            actual_day = _day(facts["receipt_date_l1"])
        elif table == "bank_transactions" and identity == tx.id and operation == "insert":
            related = frozenset({receipt_ref, bank_ref}); actual_day = _day(facts["transaction_date_l1"])
        elif table == "bank_accounts" and identity == bank_ref.id and operation == "update":
            role, related, actual_day = WriteRole.DERIVED, frozenset({tx_ref}), _day(tx.transaction_date_l1)
        elif table == "sale_orders" and row in source_refs and operation == "update":
            role, related = WriteRole.SETTLEMENT, frozenset({receipt_ref})
        elif table == "audit_logs" and operation == "insert":
            target_type, target = facts.get("entity_type"), facts.get("entity_id")
            if target_type not in ("receipts", "sale_orders") or type(target) is not int or target <= 0:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            role, related, attrs = WriteRole.AUDIT, frozenset({RowRef(target_type,target)}), (("entity_type",target_type),)
        elif table == "account_move_lines" and operation == "update" and identity in allocations:
            line = db.get(AccountMoveLine, identity)
            account = db.get(LedgerAccount, line.ledger_account_id) if line else None
            if line is None or account is None or account.ledger_id != scope.gl_ledger_id:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
            role = WriteRole.SETTLEMENT
            related = frozenset({voucher, RowRef("ledger_accounts", account.id)})
            attrs = (("is_new_voucher_line", line.move_id == move.id),)
            actual_day = _day(move.date_l1)
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table,row)); continue
        dates = frozenset() if role is WriteRole.AUDIT else frozenset({actual_day})
        writes.append(ObservedWrite(table,row,Operation(operation),role,scope,dates,
                                    record["changed_fields"],frozenset(related), attributes=attrs))
    return tuple(writes), tuple(failures)


RECEIPT_IMPACT = ImpactDecl(_resolve_receipt, _read_receipt, observe_receipt)
