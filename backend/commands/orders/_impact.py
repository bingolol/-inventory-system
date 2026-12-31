"""Exact unified effect contracts for no-invoice order creation and atomic collection.

Planning reads authorized original source facts and existing inventory/journal policy.
Observations derive identities and dates from persisted source rows, never from a
handler's asserted scope. The dispatcher owns transactions and pre-commit checks.
"""
from commands.impact_bank import _day, _journal_scope_permits, observe_bank_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from errors import BusinessError, ErrorCode
from enums import OrderStatus, PaymentMethod
from operation_result import EntityType


def _error(message):
    return BusinessError(ErrorCode.DATA_INTEGRITY_ERROR, data={"details": message})


def _model(sale):
    from models import SaleOrder, PurchaseOrder, SaleItem, PurchaseItem
    return (SaleOrder, SaleItem) if sale else (PurchaseOrder, PurchaseItem)


def _kind(sale):
    return EntityType.SALE_ORDER if sale else EntityType.PURCHASE_ORDER


def _source(db, scope, sale, identity):
    model, _ = _model(sale)
    result = db.query(model).filter_by(account_id=scope.account_id, id=identity).one_or_none()
    if result is None:
        raise _error("原单与当前授权账本不一致")
    return result


def _business_day(order, sale):
    return _day(order.sale_date_l1 if sale else order.purchase_date_l1)


def _is_sale(cmd):
    return type(cmd).__name__ == "CreateNoInvoiceSale"


def _partner(cmd, sale):
    return cmd.data.customer_id if sale else cmd.data.supplier_id


def _partner_ref(partner_id, sale):
    return frozenset({RowRef("customers" if sale else "suppliers", partner_id)}) if partner_id else frozenset()


def _previous(cmd, db):
    # This calls the existing immutable original-request matcher. Its replay hook
    # is now pure read; replay audit is written only by the authorized dispatcher.
    return cmd.replay_if_already_applied(db)


def _read_prior(cmd, db, scope):
    return _previous(cmd, db) is not None


def _document_permit(db, scope, day, sale):
    from models import DocumentSequence

    prefix = "XS" if sale else "CG"
    old = db.query(DocumentSequence).filter_by(
        account_id=scope.account_id, doc_type=prefix, period_key=day.isoformat()).one_or_none()
    return WritePermit(
        "document_number", "document_sequences", Operation.UPDATE if old else Operation.INSERT,
        WriteRole.DERIVED, row_refs=frozenset({RowRef("document_sequences", old.id)}) if old else frozenset(),
        relation_slots=("order",), fields=frozenset({"last_number", "updated_at"}),
        expected_attrs=(("doc_type", prefix), ("period_key", day.isoformat()),
                        ("last_number", old.last_number + 1 if old else 1)),
        min_count=1, max_count=1,
    )


def _settlement_permits(db, scope, partner_id, sale, account_id, *, linked_keys=None, is_debit=None):
    """Same candidate selector as actual journal auto-reconciliation."""
    from engine_receivable import ReceivableEngine
    from models_finance import LedgerAccount

    if not partner_id:
        return ()
    account = db.get(LedgerAccount, account_id)
    engine = ReceivableEngine(db)
    rows = engine.candidate_lines_for_identity(
        ledger_id=scope.gl_ledger_id, partner_id=partner_id,
        partner_type=EntityType.CUSTOMER.value if sale else EntityType.SUPPLIER.value,
        account_type=account.account_type, is_debit=sale if is_debit is None else is_debit,
    )
    keysets = engine.linked_key_sets_for_moves({line.move_id for line, _ in rows})
    # A not-yet-created order cannot have a historic valid linked cash entry.
    eligible = [line for line, _ in rows if engine._candidate_allowed(line, keysets, linked_keys or set(), bool(linked_keys))]
    permits = []
    for line in eligible:
        ref = RowRef("account_move_lines", line.id)
        permits.extend((
            WritePermit(f"settlement_{line.id}", "account_move_lines", Operation.UPDATE, WriteRole.SETTLEMENT,
                        row_refs=frozenset({ref}), relation_slots=("voucher",),
                        fields=frozenset({"reconciled", "amount_residual_l2"}), max_count=1),
            WritePermit(f"allocation_{line.id}", "account_partial_reconciles", Operation.INSERT, WriteRole.SETTLEMENT,
                        relation_refs=frozenset({ref}), relation_slots=("voucher",), max_count=1),
        ))
    if eligible:
        permits.append(WritePermit("new_line_settlement", "account_move_lines", Operation.UPDATE,
            WriteRole.SETTLEMENT, relation_refs=frozenset({RowRef("ledger_accounts", account_id)}),
            relation_slots=("voucher",), fields=frozenset({"reconciled", "amount_residual_l2"}),
            expected_attrs=(("is_new_voucher_line", True),), max_count=len(eligible)))
    return tuple(permits)


def _resolve_order(cmd, db, scope):
    from account_codes import (
        ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, INVENTORY_GOODS, MAIN_BUSINESS_COST,
        MAIN_BUSINESS_INCOME, OTHER_PAYABLES, VAT_OUTPUT, VAT_SMALL_SCALE,
    )
    from engine_finance import FinanceEngine
    from engine_inventory import InventoryEngine
    from engine_journal import JournalEngine
    from models import Inventory, Product
    from policy.business_date import is_future_business_date
    from . import _no_invoice, _no_invoice_sale

    sale = _is_sale(cmd)
    kind, (model, item_model) = _kind(sale), _model(sale)
    table, item_table = model.__tablename__, item_model.__tablename__
    prior = _previous(cmd, db)
    if prior is not None:
        order = _source(db, scope, sale, prior["entity_id"])
        ref = RowRef(table, order.id)
        permit = WritePermit("original_replay_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_refs=frozenset({ref}), expected_attrs=(("entity_type", kind.value), ("operation", "create")),
            min_count=1, max_count=1)
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({_business_day(order, sale)}),
                          (permit,), frozenset({"order"}), proven_replay_refs=(("order", ref),))

    data, day = cmd.data, _day(cmd.data.business_date)
    partner = _partner(cmd, sale)
    if sale:
        items,_=_no_invoice_sale.validate_no_invoice_sale(cmd,db)
    else:
        purpose,items=_no_invoice.validate_no_invoice_purchase(cmd,db)

    suspended = is_future_business_date(day)
    slots = {"order"}
    permits = [
        WritePermit("order", table, Operation.INSERT, WriteRole.FACT, result_slot="order",
                    relation_refs=_partner_ref(partner, sale),
                    expected_attrs=(("source_type", "no_invoice"), ("partner_id", partner)),
                    min_count=1, max_count=1),
        WritePermit("order_final", table, Operation.UPDATE, WriteRole.FACT, row_slot="order",
                    fields=frozenset({"total_price_l1", "tax_amount_l1", "status"}), min_count=1, max_count=2),
        _document_permit(db, scope, day, sale),
        WritePermit("creation_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=("order",), expected_attrs=(("entity_type", kind.value), ("operation", "create")),
                    min_count=1, max_count=1),
        WritePermit("request_receipt", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=("order",), expected_attrs=(("entity_type", kind.value), ("operation", "record_request")),
                    min_count=1, max_count=1),
        WritePermit("order_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
                    relation_slots=("order",), expected_attrs=(("entity_type", table),), min_count=1, max_count=3),
    ]
    positive_cost = False
    engine = InventoryEngine(db)
    for row in data.items:
        product = db.query(Product).filter_by(account_id=scope.account_id, id=row.product_id).one_or_none()
        if product is None:
            raise _error("订单商品与当前授权账本不一致")
        ref = RowRef("products", product.id)
        permits.append(WritePermit(f"item_{product.id}", item_table, Operation.INSERT, WriteRole.FACT,
            relation_refs=frozenset({ref}), relation_slots=("order",),
            expected_attrs=(("quantity_l1", row.quantity),), min_count=1, max_count=1))
        if suspended:
            continue
        if sale:
            permits.append(WritePermit(f"cost_snapshot_{product.id}", item_table, Operation.UPDATE, WriteRole.DERIVED,
                relation_refs=frozenset({ref}), relation_slots=("order",),
                fields=frozenset({"unit_cost_l2"}), max_count=1))
        if not product.track_inventory_l3:
            continue
        inventory = db.query(Inventory).filter_by(account_id=scope.account_id, product_id=product.id).one_or_none()
        if sale:
            _, _, _, cost, _, _, _ = engine.prepare_outbound_cost(scope.account_id, product, row.quantity)
            positive_cost |= cost > 0
        if inventory is None:
            permits.append(WritePermit(f"new_inventory_{product.id}", "inventory", Operation.INSERT,
                WriteRole.DERIVED, relation_refs=frozenset({ref}), relation_slots=("order",), min_count=1, max_count=1))
        permits.append(WritePermit(f"inventory_{product.id}", "inventory", Operation.UPDATE, WriteRole.DERIVED,
            row_refs=frozenset({RowRef("inventory", inventory.id)}) if inventory else frozenset(),
            relation_refs=frozenset({ref}), relation_slots=("order",),
            fields=frozenset({"quantity_l4", "average_cost_l4", "total_value_l4", "last_updated"}), min_count=1, max_count=1))
        permits.append(WritePermit(f"stock_{product.id}", "stock_moves", Operation.INSERT, WriteRole.FACT,
            relation_refs=frozenset({ref}), relation_slots=("order",),
            expected_attrs=(("source_type", kind.value), ("quantity_l1", -row.quantity if sale else row.quantity)),
            min_count=1, max_count=1))

    if not suspended:
        verify_gl_ownership(db, scope, scope.gl_ledger_id)
        journal = JournalEngine(db)
        if sale:
            config = FinanceEngine(db, scope.account_id)._account_config(day)
            tax_code = VAT_SMALL_SCALE if config["taxpayer_type"] == "small_scale" else VAT_OUTPUT
            codes = [ACCOUNTS_RECEIVABLE, MAIN_BUSINESS_INCOME, tax_code]
            if positive_cost:
                codes.extend((MAIN_BUSINESS_COST, INVENTORY_GOODS))
            journal_code = "SALE"
        else:
            codes = [purpose, OTHER_PAYABLES if data.payment_method == PaymentMethod.PRIVATE_ADVANCE else ACCOUNTS_PAYABLE]
            journal_code = "PURCHASE"
        ids = [journal._get_leaf_account_id(scope.gl_ledger_id, code) for code in codes]
        if len(set(ids)) != len(ids):
            raise _error("订单凭证科目归属重复")
        layout = []
        for code, account_id in zip(codes, ids):
            if code == ACCOUNTS_RECEIVABLE:
                layout.append((account_id, partner or 0, EntityType.CUSTOMER.value))
            elif code == ACCOUNTS_PAYABLE:
                layout.append((account_id, partner or 0, EntityType.SUPPLIER.value))
            elif code == OTHER_PAYABLES:
                layout.append((account_id, None, "advancer"))
            else:
                layout.append((account_id, None, None))
        permits.extend(_journal_scope_permits(db, scope, day, kind, journal_code, ids,
                                             source_type=kind.value, source_slot="order", line_layout=tuple(layout)))
        slots.add("voucher")
        if sale or data.payment_method != PaymentMethod.PRIVATE_ADVANCE:
            permits.extend(_settlement_permits(db, scope, partner, sale, ids[0] if sale else ids[-1]))
    children=frozenset();dynamic=();dates={day}
    if not sale and data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        children=frozenset({"CreatePersonalAdvance"});slots.add("advance")
        dynamic=(("CreatePersonalAdvance","order"),("CreatePersonalAdvance","voucher"))
        dates.add(_day(data.advance_date))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset(dates),tuple(permits),frozenset(slots),
        children=children,required_children=children,required_child_counts=(("CreatePersonalAdvance",1),) if children else (),
        required_child_source_slots=dynamic)


def _read_order(cmd, db, result, scope):
    from commands.idempotency import normalize_key
    from models_finance import AccountMove
    from services.no_invoice_receipt_status import read_original_receipt

    sale = _is_sale(cmd)
    kind = _kind(sale)
    order = _source(db, scope, sale, result["entity_id"])
    original = read_original_receipt(db, order, kind.value)
    expected_rows = {x.product_id: (x.quantity, x.gross_unit_price if sale else x.unit_price) for x in cmd.data.items}
    actual_rows = {x.product_id: (x.quantity_l1, x.gross_unit_price_l1 if sale else x.unit_price_l1) for x in order.items}
    partner = order.customer_id if sale else order.supplier_id
    exact = bool(original and original["order_id"] == order.id and original["order_no"] == order.order_no
                 and _business_day(order, sale) == _day(cmd.data.business_date)
                 and order.source_type == "no_invoice" and partner == _partner(cmd, sale)
                 and order.idempotency_key == normalize_key(cmd.data.idempotency_key)
                 and expected_rows == actual_rows and len(actual_rows) == len(order.items))
    proofs = [ResultProof("order", RowRef(order.__tablename__, order.id), scope, exact)]
    if result["data"]["idempotent_replay"]:
        return tuple(proofs)
    if original is None:
        raise _error("订单首次原请求回执缺失")
    if original["original_order_status"] != OrderStatus.SUSPENDED:
        verify_gl_ownership(db, scope, scope.gl_ledger_id)
        moves = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id, source_type=kind.value,
                    source_id=order.id, is_reversal=False, state="posted").all()
        if len(moves) != 1:
            raise _error("首次订单实际原凭证未唯一核实")
        move = moves[0]
        proofs.append(ResultProof("voucher", RowRef("account_moves", move.id), scope,
                                  move.date_l1 == _business_day(order, sale) and move.move_type == kind.value))
    if not sale and cmd.data.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        from models import PersonalAdvance
        rows=db.query(PersonalAdvance).filter_by(account_id=scope.account_id,settled_entity_type="purchase_order",settled_entity_id=order.id).all()
        if len(rows)!=1:raise _error("无票采购实际个人垫付来源不唯一")
        pa=rows[0];amount=pa.amount_l2 if pa.amount_l2 is not None else pa.amount_l1
        receipt=original.get(EntityType.PERSONAL_ADVANCE.value) if original else None
        valid=bool(receipt and receipt["advance_id"]==pa.id and not pa.is_reversed and
            pa.advancer_name==(cmd.data.advancer_name or "").strip() and _day(pa.advance_date_l1)==_day(cmd.data.advance_date)
            and amount==order.total_price_l1 and receipt["amount"]==format(amount,"f"))
        proofs.append(ResultProof("advance",RowRef("personal_advances",pa.id),scope,True,valid))
    return tuple(proofs)


def _observed_settlement(db, records, scope, voucher):
    from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount

    writes, errors, allocation_lines = [], [], set()
    for r in records:
        if r["table"] != "account_partial_reconciles":
            continue
        row = db.get(AccountPartialReconcile, r["row_id"])
        if r["operation"] != "insert" or row is None or row.ledger_id != scope.gl_ledger_id:
            errors.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles"))
            continue
        lines = [db.get(AccountMoveLine, i) for i in (row.debit_move_id, row.credit_move_id)]
        if any(line is None for line in lines) or sum(line.move_id == voucher.id for line in lines) != 1:
            errors.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles"))
            continue
        for line in lines:
            move = db.get(AccountMove, line.move_id)
            account = db.get(LedgerAccount, line.ledger_account_id)
            if move is None or account is None or move.ledger_id != scope.gl_ledger_id or account.ledger_id != scope.gl_ledger_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "account_move_lines"))
            allocation_lines.add(line.id)
        target = next(line for line in lines if line.move_id != voucher.id)
        writes.append(ObservedWrite("account_partial_reconciles", RowRef("account_partial_reconciles", row.id),
            Operation.INSERT, WriteRole.SETTLEMENT, scope, frozenset({_day(voucher.date_l1)}), r["changed_fields"],
            frozenset({RowRef("account_moves", voucher.id), RowRef("account_move_lines", target.id)})))
    for r in records:
        if r["table"] != "account_move_lines" or r["operation"] != "update":
            continue
        line = db.get(AccountMoveLine, r["row_id"])
        if line is None or line.id not in allocation_lines:
            errors.append(ImpactViolation("UNOBSERVED_WRITE", "account_move_lines"))
            continue
        writes.append(ObservedWrite("account_move_lines", RowRef("account_move_lines", line.id), Operation.UPDATE,
            WriteRole.SETTLEMENT, scope, frozenset({_day(voucher.date_l1)}), r["changed_fields"],
            frozenset({RowRef("account_moves", voucher.id), RowRef("ledger_accounts", line.ledger_account_id)}),
            attributes=(("is_new_voucher_line", line.move_id == voucher.id),)))
    return writes, errors


def _observe_order(db, records, scope, sale):
    from models import Product, StockMove
    from models_finance import AccountMove

    model, item_model = _model(sale)
    kind, table, item_table = _kind(sale).value, model.__tablename__, item_model.__tablename__
    owned = {table, item_table, "stock_moves", "inventory", "document_sequences", "audit_logs"}
    root_ids = {r["row_id"] for r in records if r["table"] == table and r["operation"] == "insert"}
    # The allowed replay audit is the only write of a replay frame. Actual original
    # target is sourced from the persisted operation log; the exact row permit is
    # then checked against the immutable prior-result plan by the central guard.
    if not root_ids:
        root_ids = {r["after"].get("entity_id") for r in records if r["table"] == "operation_logs"
                    and r["after"].get("entity_type") == kind}
    if len(root_ids) != 1 or any(type(i) is not int or i <= 0 for i in root_ids):
        return (), (ImpactViolation("UNOBSERVED_WRITE", table, detail="订单实际来源未唯一核实"),)
    order = _source(db, scope, sale, next(iter(root_ids)))
    ref, day = RowRef(table, order.id), _business_day(order, sale)
    journal_records = tuple(r for r in records if r["table"] not in owned
                            and r["table"] != "account_partial_reconciles"
                            and not (r["table"] == "account_move_lines" and r["operation"] == "update"))
    writes, failures = observe_bank_posting(db, journal_records, scope,
                    source_models={kind: (model, table)}, audit_targets={kind: table})
    writes, failures = list(writes), list(failures)
    moves = [db.get(AccountMove, r["row_id"]) for r in journal_records
             if r["table"] == "account_moves" and r["operation"] == "insert"]
    if any(r["table"] == "account_partial_reconciles" or
           (r["table"] == "account_move_lines" and r["operation"] == "update") for r in records):
        if len(moves) != 1 or moves[0] is None:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", "account_partial_reconciles"))
        else:
            observed, errs = _observed_settlement(db, records, scope, moves[0])
            writes.extend(observed); failures.extend(errs)

    actual_products = {item.product_id for item in order.items}
    actual_stock = {r.product_id for r in db.query(StockMove).filter_by(
        account_id=scope.account_id, source_type=kind, source_id=order.id)}
    for r in records:
        t, i, op = r["table"], r["row_id"], r["operation"]
        if t not in owned:
            continue
        if type(i) is not int or i <= 0 or op not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", t)); continue
        row, facts, prev = RowRef(t, i), r["after"], r.get("before", {})
        if t != item_table and (facts.get("account_id") != scope.account_id or
                               (op == "update" and prev.get("account_id") != scope.account_id)):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", t, row)); continue
        attrs, related, role, dates = (), {ref}, WriteRole.FACT, frozenset({day})
        if t == table and i == order.id:
            partner = facts.get("customer_id" if sale else "supplier_id")
            related.update(_partner_ref(partner, sale))
            attrs = (("source_type", facts.get("source_type")), ("partner_id", partner))
            if order.source_invoice_id is not None:
                from models import Invoice
                invoice=db.get(Invoice,order.source_invoice_id)
                if invoice is None or invoice.account_id!=scope.account_id or invoice.invoice_no!=order.auto_generated_from:
                    failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
                related.add(RowRef("invoices",invoice.id))

            dates = frozenset({_day(facts["sale_date_l1" if sale else "purchase_date_l1"])})
        elif t in (item_table, "inventory", "stock_moves"):
            product = db.get(Product, facts.get("product_id"))
            if product is None or product.account_id != scope.account_id or product.id not in actual_products:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", t, row)); continue
            related.add(RowRef("products", product.id))
            attrs = (("quantity_l1", facts.get("quantity_l1")),)
            if t == item_table:
                if facts.get("order_id") != order.id or (prev and prev.get("order_id") != order.id):
                    failures.append(ImpactViolation("UNOBSERVED_WRITE", t, row)); continue
                role = WriteRole.DERIVED if op == "update" else WriteRole.FACT
            elif t == "inventory":
                if product.id not in actual_stock:
                    failures.append(ImpactViolation("UNOBSERVED_WRITE", t, row)); continue
                role = WriteRole.DERIVED
            else:
                if facts.get("source_type") != kind or facts.get("source_id") != order.id:
                    failures.append(ImpactViolation("UNOBSERVED_WRITE", t, row)); continue
                dates = frozenset({_day(facts["move_date_l1"])})
                attrs += (("source_type", kind),)
        elif t == "document_sequences":
            role = WriteRole.DERIVED
            attrs = tuple((k, facts.get(k)) for k in ("doc_type", "period_key", "last_number"))
            prefix = "XS" if sale else "CG"
            if (facts.get("doc_type") != prefix or facts.get("period_key") != day.isoformat()
                    or not order.order_no.startswith(prefix)
                    or order.order_no.rsplit("-", 1)[-1] != f"{facts['last_number']:02d}"):
                failures.append(ImpactViolation("UNOBSERVED_WRITE", t, row)); continue
        elif t == "audit_logs" and op == "insert" and facts.get("entity_id") == order.id and facts.get("entity_type") == table:
            role, dates = WriteRole.AUDIT, frozenset()
            attrs = (("entity_type", table),)
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", t, row)); continue
        writes.append(ObservedWrite(t, row, Operation(op), role, scope, dates, r["changed_fields"],
                                    frozenset(related), attributes=attrs))
    return tuple(writes), tuple(failures)


def _observe_sale(db, records, scope):
    return _observe_order(db, records, scope, True)


def _observe_purchase(db, records, scope):
    return _observe_order(db, records, scope, False)


NO_INVOICE_SALE_IMPACT = ImpactDecl(_resolve_order, _read_order, _observe_sale, _read_prior)
NO_INVOICE_PURCHASE_IMPACT = ImpactDecl(_resolve_order, _read_order, _observe_purchase, _read_prior)


def _resolve_pair(cmd, db, scope):
    old = _previous(cmd, db)
    slots = frozenset({"sale", EntityType.RECEIPT.value, "bank_transaction"})
    dates = frozenset({_day(cmd.data.sale.business_date), _day(cmd.data.receipt_date)})
    if old is not None:
        proofs = _read_pair(cmd, db, old, scope)
        if not all(p.exists and p.verified for p in proofs):
            raise _error("原组合成功回执的实际原单关联待核对")
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, dates, (), slots,
                          proven_replay_refs=tuple((p.slot, p.ref) for p in proofs))
    permit = WritePermit("atomic_receipt_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                        relation_slots=("sale", EntityType.RECEIPT.value, "bank_transaction"),
                        expected_attrs=(("operation", "record_atomic_receipt_request"), ("entity_type", EntityType.SALE_ORDER.value)),
                        min_count=1, max_count=1)
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, dates, (permit,), slots,
                      children=frozenset({"CreateNoInvoiceSale", "CreateReceipt"}),
                      required_children=frozenset({"CreateNoInvoiceSale", "CreateReceipt"}),
                      required_child_counts=(("CreateNoInvoiceSale", 1), ("CreateReceipt", 1)))


def _pair_sources(db, scope, result):
    from models import Receipt, BankTransaction

    sale = _source(db, scope, True, result["sale_id"])
    receipt = db.query(Receipt).filter_by(account_id=scope.account_id, id=result["receipt_id"]).one_or_none()
    tx = db.query(BankTransaction).filter_by(account_id=scope.account_id, id=result["bank_transaction_id"]).one_or_none()
    if receipt is None or tx is None:
        raise _error("组合收款原次来源缺失")
    return sale, receipt, tx


def _read_pair(cmd, db, result, scope):
    sale, receipt, tx = _pair_sources(db, scope, result)
    from models import OperationLog
    from ._no_invoice_receipt import _fingerprint, _KIND
    logs = db.query(OperationLog.business_source).filter_by(account_id=scope.account_id,
                  entity_type=EntityType.SALE_ORDER.value, entity_id=sale.id, operation="record_atomic_receipt_request").all()
    source = logs[0][0] if len(logs) == 1 else None
    exact = bool(isinstance(source, dict) and source.get("kind") == _KIND
        and source.get("fingerprint") == _fingerprint(cmd.data)
        and all(source["original"].get(k) == result[k] for k in ("sale_id", "receipt_id", "bank_transaction_id"))
        and sale.customer_id == cmd.data.sale.customer_id and sale.source_type == "no_invoice"
        and _day(sale.sale_date_l1) == _day(cmd.data.sale.business_date)
        and _day(receipt.receipt_date_l1) == _day(tx.transaction_date_l1) == _day(cmd.data.receipt_date)
        and receipt.settled_entity_type == EntityType.SALE_ORDER.value and receipt.settled_entity_id == sale.id
        and receipt.bank_transaction_id == tx.id and tx.source_type == EntityType.RECEIPT.value and tx.source_id == receipt.id
        and receipt.bank_account_id == tx.bank_account_id == cmd.data.bank_account_id
        and receipt.amount_l1 == tx.amount_l1 == cmd.data.amount and tx.transaction_type == "inflow")
    return (
        ResultProof("sale", RowRef("sale_orders", sale.id), scope, exact),
        ResultProof(EntityType.RECEIPT.value, RowRef("receipts", receipt.id), scope, exact),
        ResultProof("bank_transaction", RowRef("bank_transactions", tx.id), scope, exact),
    )


def _observe_pair(db, records, scope):
    from models import OperationLog

    writes, failures = [], []
    for record in records:
        table, identity, op = record["table"], record["row_id"], record["operation"]
        if table != "operation_logs" or op != "insert" or type(identity) is not int or identity <= 0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        log = db.get(OperationLog, identity)
        if log is None or log.account_id != scope.account_id or log.entity_type != EntityType.SALE_ORDER.value or log.operation != "record_atomic_receipt_request":
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table)); continue
        source = log.business_source or {}
        result = source.get("original") or {}
        sale, receipt, tx = _pair_sources(db, scope, result)
        if log.entity_id != sale.id or receipt.settled_entity_id != sale.id or receipt.bank_transaction_id != tx.id:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table)); continue
        writes.append(ObservedWrite(table, RowRef(table, identity), Operation.INSERT, WriteRole.AUDIT,
            scope, changed_fields=record["changed_fields"],
            related=frozenset({RowRef("sale_orders", sale.id), RowRef("receipts", receipt.id),
                              RowRef("bank_transactions", tx.id)}),
            attributes=(("operation", log.operation), ("entity_type", log.entity_type))))
    return tuple(writes), tuple(failures)


NO_INVOICE_PAIR_IMPACT = ImpactDecl(_resolve_pair, _read_pair, _observe_pair, _read_prior)
