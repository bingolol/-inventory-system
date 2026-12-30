"""Bank originals are evidence, never permission to modify a closed ledger."""
from collections import Counter

from commands.impact_contract import (ImpactContractError, ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation,
    ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole)
from models_bank import BankStatement, BankStatementLine, BankReconciliation
from lineage import reads

_REASON = "只登记明确银行原件及逐行原始证据，不改变任何账务或银行账载余额"


def _prepare(cmd, db):
    from commands.bank_reconcile import prepare_statement_import
    return prepare_statement_import(cmd, db)


def _plan(cmd, db, scope):
    bank, _start, _end, _opening, _closing, _basis, facts, prior = _prepare(cmd, db)
    bank_ref = RowRef("bank_accounts", bank.id)
    slots = frozenset({"statement"})
    if prior:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.EVIDENCE, frozenset(), (), slots,
            no_financial_effect_reason=_REASON,
            proven_replay_refs=(("statement", RowRef("bank_statements", prior.id)),))
    permits = [WritePermit("original_statement", "bank_statements", Operation.INSERT, WriteRole.EVIDENCE,
        relation_refs=frozenset({bank_ref}), result_slot="statement", min_count=1, max_count=1),
        WritePermit("original_receipt", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("statement",), min_count=1, max_count=1)]
    for index, ((day, amount), count) in enumerate(Counter((d,a) for d,a,_ in facts).items()):
        permits.append(WritePermit(f"original_line_{index}", "bank_statement_lines", Operation.INSERT, WriteRole.EVIDENCE,
            relation_slots=("statement",), expected_attrs=(("day", day), ("amount", amount)), min_count=count, max_count=count))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.EVIDENCE, frozenset(), tuple(permits), slots,
                      no_financial_effect_reason=_REASON, source_refs=frozenset({bank_ref}))


def _result(cmd, db, result, scope):
    bank, *_rest, prior = _prepare(cmd, db)
    row = RowRef("bank_statements", result["id"])
    valid = bool(prior and prior.id == row.id and prior.account_id == scope.account_id
                 and result["bank_account_id"] == bank.id == prior.bank_account_id)
    return (ResultProof("statement", row, scope, True, verified=valid),)


def _observe(db, records, scope):
    writes, errors = [], []
    for record in records:
        table, rid, op = record.get("table"), record.get("row_id"), record.get("operation")
        if type(rid) is not int or rid <= 0 or op != "insert":
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        row = RowRef(table, rid); after = record.get("after", {}); attrs = (); role = WriteRole.EVIDENCE
        if table == "bank_statements":
            stmt = db.get(BankStatement, rid)
            related = frozenset({RowRef("bank_accounts", stmt.bank_account_id)}) if stmt else frozenset()
            valid = bool(stmt and stmt.account_id == after.get("account_id") == scope.account_id)
        elif table == "bank_statement_lines":
            line = db.get(BankStatementLine, rid); stmt = db.get(BankStatement, line.statement_id) if line else None
            valid = bool(stmt and stmt.account_id == scope.account_id and line.statement_id == after.get("statement_id"))
            related = frozenset({RowRef("bank_statements", stmt.id)}) if stmt else frozenset()
            attrs = (("day", after.get("transaction_date_l1")), ("amount", after.get("amount_l1")))
        elif table == "operation_logs" and after.get("entity_type") == "bank_statement" and after.get("operation") == "import":
            role = WriteRole.AUDIT; stmt = db.get(BankStatement, after.get("entity_id"))
            valid = bool(stmt and stmt.account_id == after.get("account_id") == scope.account_id)
            related = frozenset({RowRef("bank_statements", stmt.id)}) if stmt else frozenset()
        else:
            valid = False; related = frozenset()
        if not valid:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table,row)); continue
        writes.append(ObservedWrite(table,row,Operation.INSERT,role,scope,changed_fields=record["changed_fields"],related=related,attributes=attrs))
    return tuple(writes), tuple(errors)


IMPORT_STATEMENT_IMPACT = ImpactDecl(_plan, _result, _observe, read_prior=lambda cmd,db,scope: _prepare(cmd,db)[-1] is not None)


RECON_REASON = "仅登记或确认同银行同原件调节证据；不创建资金或会计凭证"


def reconciliation_source(cmd, db):
    from commands.bank_reconcile import assert_reconciliation_source_current
    from engine_bank_reconcile import BankReconcileEngine
    from errors import BusinessError, ErrorCode
    from models_bank import BankReconciliation
    from services.bank_statement_source import resolve_bank_scope, require_statement
    from utils.period import period_bounds

    if type(cmd).__name__ == "ReconcileBank":
        try:
            period_bounds(cmd.period)
        except ValueError as exc:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "对账期间不是有效月份"}) from exc
        bank = resolve_bank_scope(db, cmd.account_id, cmd.bank_account_id)
        if bank is None:
            raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={"field": "bank_account_id", "field_label": "当前账本明确银行账户（多户不得默认）"})
        stmt = require_statement(db, cmd.account_id, bank.id, cmd.period, cmd.statement_id)
        engine = BankReconcileEngine(db, cmd.account_id, bank.id, cmd.period, stmt.id)
        stmt, _balance, _fingerprint, rec = engine.reconciliation_inputs(cmd.seed or [],cmd.replaces_id,cmd.correction_reason)
        if rec is not None:
            assert_reconciliation_source_current(db, rec)
        return engine, stmt, rec
    rec = db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id, account_id=cmd.account_id).first()
    if rec is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "调节表", "order_id": cmd.reconciliation_id})
    stmt = assert_reconciliation_source_current(db, rec)
    return BankReconcileEngine(db, cmd.account_id, rec.bank_account_id, rec.period, stmt.id), stmt, rec


def _reconciliation_plan(cmd, db, scope):
    from datetime import datetime, timedelta
    from decimal import Decimal
    from engine_bank_reconcile import plan_statement_matches, plan_revision_matches, reconciliation_lines_snapshot, _seed_direction
    from models import BankTransaction
    from models_bank import ReconciliationItem
    from errors import BusinessError, ErrorCode

    engine, stmt, rec = reconciliation_source(cmd, db)
    name = type(cmd).__name__; stmt_ref = RowRef("bank_statements", stmt.id)
    root_ref = RowRef("bank_reconciliations", rec.id) if rec else None
    slots = frozenset({"reconciliation"}); permits = []
    def replay():
        return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),(),slots,
                          no_financial_effect_reason=RECON_REASON, proven_replay_refs=(("reconciliation",root_ref),))
    def audit():
        return WritePermit("operation", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                           relation_slots=("reconciliation",), min_count=1,max_count=1)
    lines = db.query(BankStatementLine).filter_by(statement_id=stmt.id).all()
    if name == "ReconcileBank":
        if rec is not None: return replay()
        txs = db.query(BankTransaction).filter(BankTransaction.account_id==scope.account_id,
            BankTransaction.bank_account_id==stmt.bank_account_id,
            BankTransaction.transaction_date_l1>=datetime.combine(engine.period_start,datetime.min.time()),
            BankTransaction.transaction_date_l1<datetime.combine(engine.period_end+timedelta(days=1),datetime.min.time())).all()
        pairs = plan_revision_matches(txs, lines) if cmd.replaces_id else plan_statement_matches(txs, lines)
        if not cmd.replaces_id and any(line.matched_tx_ids or line.is_fee or line.match_group_id for line in lines):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原件已有无可核实归属的匹配，等待正式核对"})
        attrs=(("seed_payload",cmd.seed or []),)
        if cmd.replaces_id:
            old_ref=RowRef("bank_reconciliations",cmd.replaces_id)
            attrs+=(("supersedes_id",cmd.replaces_id),("correction_reason",cmd.correction_reason.strip()),("correction_operator",cmd.operator))
            permits.append(WritePermit("archive_previous","bank_reconciliations",Operation.UPDATE,WriteRole.EVIDENCE,
                row_refs=frozenset({old_ref}),relation_slots=("reconciliation",),
                fields=frozenset({"archived_matches","superseded_by_id"}),
                expected_attrs=(("archived_matches",reconciliation_lines_snapshot(lines)),),min_count=1,max_count=1))
        permits.append(WritePermit("reconciliation", "bank_reconciliations",Operation.INSERT,WriteRole.EVIDENCE,
            result_slot="reconciliation",relation_refs=frozenset({stmt_ref}),expected_attrs=attrs,min_count=1,max_count=1))
        permits.append(WritePermit("calculation", "bank_reconciliations",Operation.UPDATE,WriteRole.EVIDENCE,
            row_slot="reconciliation",relation_refs=frozenset({stmt_ref}),fields=frozenset({"statement_balance_l1","adjusted_book_l4","adjusted_statement_l4","balanced","status"}),max_count=1))
        for sid, ids in pairs.items():
            if tuple(next(line for line in lines if line.id==sid).matched_tx_ids or ())==tuple(ids):continue
            permits.append(WritePermit(f"match_{sid}","bank_statement_lines",Operation.UPDATE,WriteRole.EVIDENCE,
                row_refs=frozenset({RowRef("bank_statement_lines",sid)}), relation_refs=frozenset({stmt_ref,*[RowRef("bank_transactions",i) for i in ids]}),
                expected_attrs=(("matched_tx_ids",tuple(ids)),),fields=frozenset({"matched_tx_ids","match_group_id"}),min_count=1,max_count=1))
        for i, ((item_type, amount, direction), count) in enumerate(Counter((seed["item_type"], Decimal(str(seed["amount"])), _seed_direction(seed)) for seed in (cmd.seed or [])).items()):
            permits.append(WritePermit(f"seed_{i}","reconciliation_items",Operation.INSERT,WriteRole.EVIDENCE,
                relation_slots=("reconciliation",),expected_attrs=(("item_type",item_type),("amount",amount),("direction",direction),("source_ids",())),min_count=count,max_count=count))
        matched_tx={i for ids in pairs.values() for i in ids}
        for line in lines:
            if line.id in pairs: continue
            ref=RowRef("bank_statement_lines",line.id); direction="in" if line.amount_l1>=0 else "out"
            typ="bank_received_not_book" if direction=="in" else "bank_paid_not_book"
            permits.append(WritePermit(f"unmatched_statement_{line.id}","reconciliation_items",Operation.INSERT,WriteRole.EVIDENCE,
                relation_slots=("reconciliation",),relation_refs=frozenset({ref}),expected_attrs=(("item_type",typ),("amount",abs(line.amount_l1)),("direction",direction),("source_ids",(line.id,))),min_count=1,max_count=1))
        for tx in txs:
            if tx.id in matched_tx: continue
            ref=RowRef("bank_transactions",tx.id); direction="in" if tx.transaction_type=="inflow" else "out"
            typ="book_received_not_bank" if direction=="in" else "book_paid_not_bank"
            permits.append(WritePermit(f"unmatched_transaction_{tx.id}","reconciliation_items",Operation.INSERT,WriteRole.EVIDENCE,
                relation_slots=("reconciliation",),relation_refs=frozenset({ref}),expected_attrs=(("item_type",typ),("amount",abs(tx.amount_l1)),("direction",direction),("source_ids",(tx.id,))),min_count=1,max_count=1))
    elif name == "ForceMatchBankReconciliation":
        selected=set(cmd.stmt_line_ids or []); txs=set(cmd.bank_tx_ids or [])
        chosen=[line for line in lines if line.id in selected]
        if len(chosen)!=len(selected) or not chosen or not txs:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"需要同原件真实双方ID"})
        if all(set(line.matched_tx_ids or [])==txs for line in chosen): return replay()
        for line in chosen:
            permits.append(WritePermit(f"match_{line.id}","bank_statement_lines",Operation.UPDATE,WriteRole.EVIDENCE,
                row_refs=frozenset({RowRef("bank_statement_lines",line.id)}),relation_refs=frozenset({stmt_ref,*[RowRef("bank_transactions",i) for i in txs]}),
                expected_attrs=(("matched_tx_ids",tuple(cmd.bank_tx_ids)),),fields=frozenset({"matched_tx_ids","match_group_id"}),min_count=1,max_count=1))
        for item in db.query(ReconciliationItem).filter_by(reconciliation_id=rec.id).all():
            ids=set(item.source_ids or []); targets=selected if item.item_type.startswith("bank_") else txs if item.item_type.startswith("book_") else set()
            if ids and ids<=targets and not item.resolved:
                permits.append(WritePermit(f"resolve_{item.id}","reconciliation_items",Operation.UPDATE,WriteRole.EVIDENCE,
                    row_refs=frozenset({RowRef("reconciliation_items",item.id)}),relation_slots=("reconciliation",),
                    fields=frozenset({"resolved","resolved_in"}),expected_attrs=(("resolved",True),),min_count=1,max_count=1))
        permits.append(WritePermit("calculation","bank_reconciliations",Operation.UPDATE,WriteRole.EVIDENCE,
            row_refs=frozenset({root_ref}), relation_refs=frozenset({stmt_ref}),fields=frozenset({"adjusted_book_l4","adjusted_statement_l4","balanced","status"}),max_count=1))
    elif name == "ConfirmBankReconciliation":
        if rec.status=="confirmed": return replay()
        permits.append(WritePermit("confirm","bank_reconciliations",Operation.UPDATE,WriteRole.EVIDENCE,
            row_refs=frozenset({root_ref}),relation_refs=frozenset({stmt_ref}),fields=frozenset({"status","confirmed_at","confirmed_by"}),
            expected_attrs=(("status","confirmed"),),min_count=1,max_count=1))
    else: raise ImpactContractError("unexpected bank evidence command", "银行原件影响声明调用了未识别的命令")
    permits.append(audit())
    return ImpactPlan(name,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),slots,no_financial_effect_reason=RECON_REASON)


@reads(BankReconciliation.book_balance_l4)
@reads(BankReconciliation.adjusted_book_l4)
@reads(BankReconciliation.adjusted_statement_l4)
def verify_actual_reconciliation_values(db,rec):
    from services.bank_statement_source import require_reconciliation_statement
    from services.bank_book_balance import require_bank_book_balance
    from engine_bank_reconcile import BankReconcileEngine
    from utils.period import period_bounds
    stmt=require_reconciliation_statement(db,rec)
    engine=BankReconcileEngine(db,rec.account_id,rec.bank_account_id,rec.period,stmt.id)
    _start,cutoff=period_bounds(rec.period)
    ob,os,balanced=engine.calculate_balances(rec)
    return (rec.statement_balance_l1==stmt.closing_balance_l1 and rec.book_balance_l4==require_bank_book_balance(db,rec.account_id,rec.bank_account_id,cutoff)
            and rec.adjusted_book_l4==ob and rec.adjusted_statement_l4==os and rec.balanced==balanced)

def _reconciliation_result(cmd,db,result,scope):
    from models_bank import BankReconciliation
    if type(cmd).__name__=="ReconcileBank":
        row=db.get(BankReconciliation,result["id"])
        valid=bool(row and row.account_id==scope.account_id and row.period==cmd.period
                   and row.statement_id==result["statement_id"] and row.bank_account_id==result["bank_account_id"])
        if valid and cmd.replaces_id:
            old=db.get(BankReconciliation,cmd.replaces_id)
            valid=bool(old and row.supersedes_id==old.id and old.superseded_by_id==row.id
                       and row.correction_reason==cmd.correction_reason.strip() and row.correction_operator==cmd.operator
                       and old.archived_matches is not None)
    else:
        row=db.get(BankReconciliation,cmd.reconciliation_id)
        valid=bool(row and row.account_id==scope.account_id and (type(cmd).__name__!="ConfirmBankReconciliation" or row.status=="confirmed"))
    valid=bool(valid and verify_actual_reconciliation_values(db,row))
    identity=result["id"] if type(cmd).__name__=="ReconcileBank" else cmd.reconciliation_id
    return (ResultProof("reconciliation",RowRef("bank_reconciliations",identity),scope,True,verified=valid),)


def _observe_reconciliation(db,records,scope):
    from models_bank import BankReconciliation, ReconciliationItem
    from models import BankTransaction
    writes,errors=[],[]
    for record in records:
        table,rid,op=record.get("table"),record.get("row_id"),record.get("operation")
        if type(rid) is not int or rid<=0 or op not in ("insert","update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",table or "")); continue
        row=RowRef(table,rid); after=record.get("after",{}); related=set(); attrs={}; role=WriteRole.EVIDENCE; rec=None
        if table=="bank_reconciliations":
            rec=db.get(BankReconciliation,rid); attrs["status"]=after.get("status")
            attrs.update((name, after.get(name)) for name in ("seed_payload","supersedes_id","superseded_by_id","correction_reason","correction_operator","archived_matches"))
            if rec:
                related.add(RowRef("bank_statements",rec.statement_id))
                if after.get("superseded_by_id"):
                    successor=db.get(BankReconciliation,after["superseded_by_id"])
                    if (not successor or successor.account_id!=scope.account_id or successor.statement_id!=rec.statement_id
                            or successor.supersedes_id!=rec.id):
                        errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row))
                    else: related.add(RowRef("bank_reconciliations",successor.id))
        elif table=="bank_statement_lines" and op=="update":
            line=db.get(BankStatementLine,rid)
            if line:
                stmt=db.get(BankStatement,line.statement_id)
                rec=db.query(BankReconciliation).filter_by(account_id=scope.account_id,statement_id=line.statement_id,superseded_by_id=None).one_or_none()
                related.add(RowRef("bank_statements",line.statement_id)); ids=tuple(after.get("matched_tx_ids") or ())
                for identity in ids:
                    tx=db.get(BankTransaction,identity)
                    if not tx or not stmt or tx.account_id!=scope.account_id or tx.bank_account_id!=stmt.bank_account_id:
                        errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row)); break
                    related.add(RowRef("bank_transactions",identity))
                attrs.update(matched_tx_ids=ids,is_fee=after.get("is_fee"))
        elif table=="reconciliation_items":
            item=db.get(ReconciliationItem,rid)
            if item:
                rec=db.get(BankReconciliation,item.reconciliation_id)
                ids=tuple(after.get("source_ids") or ())
                for identity in ids:
                    if item.item_type.startswith("bank_"):
                        source=db.get(BankStatementLine,identity)
                        if not source or not rec or source.statement_id!=rec.statement_id: errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row)); break
                        related.add(RowRef("bank_statement_lines",identity))
                    elif item.item_type.startswith("book_"):
                        tx=db.get(BankTransaction,identity)
                        if not tx or not rec or tx.account_id!=scope.account_id or tx.bank_account_id!=rec.bank_account_id: errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row)); break
                        related.add(RowRef("bank_transactions",identity))
                    else:
                        errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row)); break
                attrs.update(item_type=after.get("item_type"),amount=after.get("amount_l2"),direction=after.get("direction"),source_ids=ids,action=after.get("action"),resolved=after.get("resolved"),fee_kind=after.get("fee_kind"),fee_basis=after.get("fee_basis"),fee_confirmed_by=after.get("fee_confirmed_by"))
        elif table=="operation_logs" and after.get("entity_type")=="bank_reconciliation" and op=="insert":
            rec=db.get(BankReconciliation,after.get("entity_id")); role=WriteRole.AUDIT
        if not rec or rec.account_id!=scope.account_id or not rec.statement_id:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row)); continue
        if table!="bank_reconciliations": related.add(RowRef("bank_reconciliations",rec.id))
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,changed_fields=record["changed_fields"],related=frozenset(related),attributes=tuple(attrs.items())))
    return tuple(writes),tuple(errors)


RECONCILIATION_EVIDENCE_IMPACT=ImpactDecl(_reconciliation_plan,_reconciliation_result,_observe_reconciliation)


def _fee_kind_plan(cmd,db,scope):
    from commands.bank_reconcile import fee_confirmation_facts
    rec,item,line,replay=fee_confirmation_facts(cmd,db)
    ref=RowRef("bank_reconciliations",rec.id);itemref=RowRef("reconciliation_items",item.id);slots=frozenset({"reconciliation"})
    if replay:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(),slots,
            no_financial_effect_reason=RECON_REASON,proven_replay_refs=(("reconciliation",ref),))
    permits=(WritePermit("confirmed_original_kind","reconciliation_items",Operation.UPDATE,WriteRole.EVIDENCE,
        row_refs=frozenset({itemref}),relation_refs=frozenset({ref,RowRef("bank_statement_lines",line.id)}),
        fields=frozenset({"fee_kind","fee_basis","fee_confirmed_by","action"}),
        expected_attrs=(("fee_kind",cmd.fee_kind),("fee_basis",cmd.basis.strip()),("fee_confirmed_by",cmd.operator),("action","generate_entry")),min_count=1,max_count=1),
        WritePermit("confirmation_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
        relation_slots=("reconciliation",),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),permits,slots,
        no_financial_effect_reason=RECON_REASON)


def _fee_kind_result(cmd,db,result,scope):
    from models_bank import ReconciliationItem
    row=db.get(BankReconciliation,cmd.reconciliation_id);item=db.get(ReconciliationItem,cmd.item_id)
    valid=bool(row and item and row.account_id==scope.account_id and item.reconciliation_id==row.id
        and item.source_ids==[cmd.statement_line_id] and item.fee_kind==cmd.fee_kind
        and item.fee_basis==cmd.basis.strip() and item.fee_confirmed_by==cmd.operator
        and result["item_id"]==item.id and result["statement_line_id"]==cmd.statement_line_id
        and result["fee_kind"]==item.fee_kind)
    return (ResultProof("reconciliation",RowRef("bank_reconciliations",cmd.reconciliation_id),scope,True,verified=valid),)


CONFIRM_FEE_KIND_IMPACT=ImpactDecl(_fee_kind_plan,_fee_kind_result,_observe_reconciliation)
