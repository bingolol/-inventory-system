"""Actual period-scoped cash-flow presentation source, not another cash write."""
from commands.impact_bank import _day
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from models import BankTransaction, BankTransactionClassification
from operation_result import EntityType, OperationResult, OperationType


def _load(cmd, db, account_id):
    from commands.bank_commands import _require_classifiable_transaction
    _require_classifiable_transaction(cmd, db)
    tx = db.get(BankTransaction, cmd.bank_transaction_id)
    rows = db.query(BankTransactionClassification).filter_by(bank_transaction_id=tx.id).all()
    if any(row.account_id != account_id for row in rows):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "分类历史与实际流水账套不一致"})
    active = [row for row in rows if row.is_active]
    if len(active) > 1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details": "存在相互冲突的当前现金流分类"})
    return tx, active[0] if active else None


def _claim_matches(cmd, active):
    from commands.bank_commands import _classify_item_code
    return bool(active and active.cash_flow_item_code_l1 == _classify_item_code(cmd)
                and active.basis_l1 == (cmd.data.basis or "").strip())


def replay_claim(cmd, db):
    _, active = _load(cmd, db, cmd.account_id)
    if not _claim_matches(cmd, active): return None
    return OperationResult(operation=OperationType.UPDATE, entity_type=EntityType.BANK_ENTRY,
        entity_id=cmd.bank_transaction_id, summary="同次现金流分类未变化",
        ai_hint="返回当前已认领的分类，不重复写入。", changes={},
        data={"cash_flow_item_code": active.cash_flow_item_code_l1, "classification_id": active.id}, success=True).to_dict()


def _resolve(cmd, db, scope):
    from commands.bank_commands import _classify_item_code
    tx, active = _load(cmd, db, scope.account_id)
    tx_ref = RowRef("bank_transactions", tx.id); table="bank_transaction_classifications"
    slots = frozenset({"transaction","classification"}); day=_day(tx.transaction_date_l1)
    classify = type(cmd).__name__ == "ClassifyBankTransaction"
    if classify and _claim_matches(cmd, active):
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),(),slots,
            proven_replay_refs=(("transaction",tx_ref),("classification",RowRef(table,active.id))))
    permits = [WritePermit("classification_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
        relation_slots=("transaction",), expected_attrs=(("entity_type",EntityType.BANK_ENTRY.value),("operation","update")),min_count=1,max_count=1)]
    if active:
        permits.append(WritePermit("revoke_original_classification",table,Operation.UPDATE,WriteRole.FACT,
            row_refs=frozenset({RowRef(table,active.id)}),relation_slots=("transaction",),
            fields=frozenset({"is_active","revoked_at","revoked_reason"}),
            expected_attrs=(("prior_active",True),("is_active",False)),min_count=1,max_count=1))
    if classify:
        permits.append(WritePermit("classify_source",table,Operation.INSERT,WriteRole.FACT,result_slot="classification",
            relation_slots=("transaction",), expected_attrs=(("is_active",True),("cash_flow_item_code_l1",_classify_item_code(cmd)),
            ("basis_l1",(cmd.data.basis or "").strip())),min_count=1,max_count=1))
    elif active is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"该流水无有效分类认领，不能撤销"})
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),slots)


def _result(cmd, db, result, scope):
    tx_id = result["entity_id"]; identity = result["data"]["classification_id"]
    tx = db.get(BankTransaction,tx_id); claim = db.get(BankTransactionClassification,identity)
    valid = bool(tx and claim and tx.account_id==claim.account_id==scope.account_id and claim.bank_transaction_id==tx.id
                 and claim.is_active == (type(cmd).__name__=="ClassifyBankTransaction"))
    return (ResultProof("transaction",RowRef("bank_transactions",tx_id),scope,True,verified=valid),
            ResultProof("classification",RowRef("bank_transaction_classifications",identity),scope,True,verified=valid))


def _observe(db, records, scope):
    writes, errors = [], []
    for rec in records:
        table, op, identity=rec.get("table"),rec.get("operation"),rec.get("row_id")
        if type(identity) is not int or identity <= 0 or op not in ("insert","update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        row=RowRef(table,identity); facts,before=rec.get("after",{}),rec.get("before",{})
        if facts.get("account_id")!=scope.account_id or (op=="update" and before.get("account_id")!=scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        if table=="bank_transaction_classifications":
            tx_id=facts.get("bank_transaction_id"); claim=db.get(BankTransactionClassification,identity)
            if claim is None:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",table,row));continue
            attrs=(("is_active",facts.get("is_active")),("prior_active",before.get("is_active")),
                   ("cash_flow_item_code_l1",claim.cash_flow_item_code_l1),("basis_l1",claim.basis_l1));role=WriteRole.FACT
        elif table=="operation_logs" and op=="insert" and facts.get("entity_type")==EntityType.BANK_ENTRY.value:
            tx_id=facts.get("entity_id");attrs=(("entity_type",EntityType.BANK_ENTRY.value),("operation",facts.get("operation")));role=WriteRole.AUDIT
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        tx=db.get(BankTransaction,tx_id) if type(tx_id) is int else None
        if tx is None or tx.account_id!=scope.account_id:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,frozenset({_day(tx.transaction_date_l1)}) if role is WriteRole.FACT else frozenset(),rec["changed_fields"],frozenset({RowRef("bank_transactions",tx.id)}),attributes=attrs))
    return tuple(writes),tuple(errors)


BANK_CLASSIFICATION_IMPACT=ImpactDecl(_resolve,_result,_observe,read_prior=lambda cmd,db,scope: replay_claim(cmd,db) is not None)
