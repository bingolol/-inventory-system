"""Exact single original bank fee posting and its evidence-only aggregate parent."""
from dataclasses import replace
from commands.impact_contract import ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation, ResultProof, RowRef, WritePermit, WriteRole
from commands.impact_bank import _bank_journal_permits, observe_bank_posting
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from errors import BusinessError, ErrorCode
from models_bank import BankReconciliation
from services.bank_fee_source import actual_fee_source, require_unposted_fee, fee_receipt, KIND
from commands.bank_reconciliation_observations import fee_parent_sources

CHILD="PostReconciliationFee"


def _parent_plan(cmd,db,scope):
    rec, pending, _existing = fee_parent_sources(cmd,db)
    ref=RowRef("bank_reconciliations",rec.id);slots=frozenset({"reconciliation"})
    if not pending:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(),slots,
            no_financial_effect_reason="原真实手续费回执只读重放，无新的会计事实",proven_replay_refs=(("reconciliation",ref),))
    permits=(WritePermit("refresh_actual_bank_book",ref.table,Operation.UPDATE,WriteRole.EVIDENCE,
        row_refs=frozenset({ref}),fields=frozenset({"seed_payload","book_balance_l4","adjusted_book_l4","adjusted_statement_l4","balanced","status"}),max_count=1),
        WritePermit("fee_batch_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("reconciliation",),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),permits,slots,
        no_financial_effect_reason="父只汇总真实调节事项；每个具体银行原件独立入账并逐日校验",children=frozenset({CHILD}),
        required_child_counts=((CHILD,len(pending)),),required_child_sources=tuple((CHILD,RowRef("reconciliation_items",i.id)) for i in pending))


def _parent_result(cmd,db,result,scope):
    rec=db.get(BankReconciliation,cmd.reconciliation_id)
    valid=bool(rec and rec.account_id==scope.account_id and all(fee_receipt(db,scope.account_id,entry["item_id"]) is not None for entry in result["entries"]))
    if valid and result["generated"]:
        from commands.impact_bank_statement import verify_actual_reconciliation_values
        valid=verify_actual_reconciliation_values(db,rec)
    return (ResultProof("reconciliation",RowRef("bank_reconciliations",cmd.reconciliation_id),scope,True,verified=valid),)


def _parent_observe(db,records,scope):
    from commands.impact_bank_statement import _observe_reconciliation
    return _observe_reconciliation(db,records,scope)


def _child_plan(cmd,db,scope):
    parent=db.info.get(IMPACT_FRAME_KEY)
    item,rec,line,day,amount,direction=require_unposted_fee(db,scope.account_id,cmd.item_id)
    root=RowRef("reconciliation_items",item.id); bank=RowRef("bank_accounts",rec.bank_account_id); original=RowRef("bank_statement_lines",line.id)
    if not parent or type(parent.cmd).__name__!="GenerateReconciliationEntry" or parent.cmd.reconciliation_id!=rec.id or (CHILD,root) not in parent.plan.required_child_sources:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"银行原件过账仅可作为确切调节表父命令的已声明子项"})
    permits=[WritePermit("bank_fact","bank_transactions",Operation.INSERT,WriteRole.FACT,result_slot="bank_transaction",
        relation_refs=frozenset({bank,root}),expected_attrs=(("amount",amount),("direction",direction)),min_count=1,max_count=1),
        WritePermit("bank_balance","bank_accounts",Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({bank}),
            relation_slots=("bank_transaction",),fields=frozenset({"balance_l4"}),min_count=1,max_count=1),
        WritePermit("link_actual_original",original.table,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({original}),
            relation_slots=("bank_transaction",),fields=frozenset({"matched_tx_ids"}),min_count=1,max_count=1),
        WritePermit("resolve_original_item",root.table,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({root}),
            relation_slots=("voucher",),fields=frozenset({"resolved","generated_move_id"}),expected_attrs=(("resolved",True),),min_count=1,max_count=1),
        WritePermit("actual_fee_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("item",),min_count=1,max_count=1)]
    permits.extend(_bank_journal_permits(db,scope,day,direction,amount,source_type=KIND,source_slot="item"))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset({"item","bank_transaction","voucher"}),source_refs=frozenset({root}))


def _child_result(cmd,db,result,scope):
    receipt=fee_receipt(db,scope.account_id,cmd.item_id)
    if receipt is None: raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"手续费真实回执无证"})
    item,_rec,_line,voucher,tx=receipt
    return tuple(ResultProof(slot,RowRef(table,identity),scope,True,verified=result[key]==identity) for slot,table,identity,key in (
        ("item","reconciliation_items",item.id,"item_id"),("voucher","account_moves",voucher.id,"voucher_id"),("bank_transaction","bank_transactions",tx.id,"bank_transaction_id")))


def _source_resolver(db,scope,facts,move):
    item,rec,line,day,amount,direction=actual_fee_source(db,scope.account_id,facts["source_id"])
    if move.date_l1!=day: raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"手续费凭证日期不是原件真实日"})
    return RowRef("reconciliation_items",item.id)


def _child_observe(db,records,scope):
    from models_finance import AccountMove
    inserted=[db.get(AccountMove,r["row_id"]) for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(inserted)!=1 or inserted[0] is None:
        return (), (ImpactViolation("UNOBSERVED_WRITE",detail="fee voucher missing"),)
    receipt=fee_receipt(db,scope.account_id,inserted[0].source_id)
    if receipt is None:return (), (ImpactViolation("UNOBSERVED_WRITE",detail="fee source receipt missing"),)
    item,rec,line,voucher,tx=receipt;day=line.transaction_date_l1
    root=RowRef("reconciliation_items",item.id);txref=RowRef("bank_transactions",tx.id);vref=RowRef("account_moves",voucher.id)
    shared=tuple(r for r in records if r.get("table") not in ("reconciliation_items","bank_statement_lines"))
    writes,errors=map(list,observe_bank_posting(db,shared,scope,source_resolvers={KIND:_source_resolver},audit_targets={KIND:"reconciliation_items"}))
    for i,w in enumerate(writes):
        if w.row==txref:
            actual=next(r for r in shared if r.get("table")==txref.table and r.get("row_id")==txref.id and r.get("operation")=="insert")
            facts=actual["after"]
            if facts.get("source_type")!=KIND or facts.get("source_id")!=item.id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",txref.table,txref));continue
            writes[i]=replace(w,related=w.related|{root},attributes=(("amount",facts.get("amount_l1")),("direction","out" if tx.transaction_type=="outflow" else "in")))
    for r in records:
        table,identity,op=r.get("table"),r.get("row_id"),r.get("operation")
        if table not in ("reconciliation_items","bank_statement_lines"):continue
        facts=r.get("after",{}); before=r.get("before",{}); row=RowRef(table,identity)
        if table==root.table and row==root and op=="update" and before.get("reconciliation_id")==facts.get("reconciliation_id")==rec.id and facts.get("generated_move_id")==voucher.id and facts.get("resolved") is True:
            related=frozenset({vref});attrs=(("resolved",True),)
        elif table=="bank_statement_lines" and identity==line.id and op=="update" and before.get("statement_id")==facts.get("statement_id")==line.statement_id and facts.get("matched_tx_ids")==[tx.id]:
            related=frozenset({txref});attrs=()
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        writes.append(ObservedWrite(table,row,Operation.UPDATE,WriteRole.FACT,scope,frozenset({day}),r["changed_fields"],related,attributes=attrs))
    return tuple(writes),tuple(errors)


FEE_PARENT_IMPACT=ImpactDecl(_parent_plan,_parent_result,_parent_observe)
FEE_CHILD_IMPACT=ImpactDecl(_child_plan,_child_result,_child_observe)
