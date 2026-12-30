"""Project labor confirmation changes only the exact existing human evidence."""
import models
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from enums import LaborEngagement, ProjectCostEntryType
from errors import BusinessError, ErrorCode
from models_facts import BusinessFactRecord
from operation_result import EntityType

ENTRY=models.ProjectCostEntry.__tablename__
FACT=BusinessFactRecord.__tablename__
SUBJECT=EntityType.PROJECT_COST_ENTRY.value
REASON="确认待核人工性质，只维护原归集事实证据，不能修改任何项目金额、凭证、库存或付款"


def actual_labor(cmd,db):
    entry=db.query(models.ProjectCostEntry).filter_by(account_id=cmd.account_id,id=cmd.entry_id).first()
    if entry is None:
        raise BusinessError(code=ErrorCode.PROJECT_COST_ENTRY_NOT_FOUND,data={"entry_id":cmd.entry_id})
    if entry.entry_type!=ProjectCostEntryType.LABOR:
        raise BusinessError(code=ErrorCode.PROJECT_LABOR_CONFIRM_INVALID,
            data={"details":f"归集行 #{entry.id} 不是人工行，没有用工性质可确认"})
    parent=db.query(models.Project).filter_by(account_id=cmd.account_id,id=entry.project_id).first()
    if parent is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原人工归集行项目归属不明"})
    row=db.query(BusinessFactRecord).filter_by(account_id=cmd.account_id,subject_type=SUBJECT,
        subject_id=entry.id,fact_kind="labor_engagement").first()
    if row is None or row.value not in (LaborEngagement.PENDING,cmd.data.labor_engagement):
        current=row.value if row else None
        raise BusinessError(code=ErrorCode.PROJECT_LABOR_CONFIRM_INVALID,
            data={"details":f"归集行 #{entry.id} 当前用工性质不是待核（{current or '无事实记录'}），改判请走业务事实更正入口"})
    return entry,row


def _resolve(cmd,db,scope):
    entry,row=actual_labor(cmd,db)
    target=RowRef(ENTRY,entry.id);fact=RowRef(FACT,row.id)
    slots=frozenset({"entry","fact"})
    if row.value==cmd.data.labor_engagement:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),(),slots,
                          no_financial_effect_reason=REASON)
    permits=(
        WritePermit("confirm_original_fact",FACT,Operation.UPDATE,WriteRole.EVIDENCE,
            row_refs=frozenset({fact}),relation_refs=frozenset({target}),
            fields=frozenset({"value","source_type","source_detail","confirmed","operator","updated_at"}),
            expected_attrs=(("value",cmd.data.labor_engagement),("source_type",cmd.data.labor_evidence_source),
                ("source_detail",cmd.data.labor_evidence_detail.strip()),("confirmed",True),("operator",cmd.operator)),
            min_count=1,max_count=1),
        WritePermit("labor_evidence_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("entry",),expected_attrs=(("entity_type",SUBJECT),("operation","update")),
            min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),permits,slots,
                      no_financial_effect_reason=REASON)


def _read_result(cmd,db,result,scope):
    entry,row=actual_labor(cmd,db)
    return (ResultProof("entry",RowRef(ENTRY,entry.id),scope,True,result["entity_id"]==entry.id),
        ResultProof("fact",RowRef(FACT,row.id),scope,True,row.value==cmd.data.labor_engagement))


def _observe(db,records,scope):
    writes,violations=[],[]
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if not table or type(identity) is not int or identity<=0:
            violations.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        ref=RowRef(table,identity);before,after=record.get("before",{}),record.get("after",{});facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        if table==FACT and operation=="update" and facts.get("subject_type")==SUBJECT and facts.get("fact_kind")=="labor_engagement":
            target=facts.get("subject_id");role=WriteRole.EVIDENCE
            attrs=tuple((k,facts.get(k)) for k in ("value","source_type","source_detail","confirmed","operator"))
        elif table=="operation_logs" and operation=="insert" and facts.get("entity_type")==SUBJECT:
            target=facts.get("entity_id");role=WriteRole.AUDIT
            attrs=(("entity_type",SUBJECT),("operation",facts.get("operation")))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        if type(target) is not int or target<=0:
            violations.append(ImpactViolation("UNOBSERVED_WRITE",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,
            changed_fields=record["changed_fields"],related=frozenset({RowRef(ENTRY,target)}),attributes=attrs))
    return tuple(writes),tuple(violations)


PROJECT_LABOR_IMPACT=ImpactDecl(_resolve,_read_result,_observe)
