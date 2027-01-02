"""Project material issue: exact stock movement and production-cost source."""
from enums import AccountMoveState, ProjectCostEntryType
from decimal import Decimal

import models
from commands.impact_journal import journal_day as _day, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import journal_plan
from commands.impact_stock_source import outbound_permits, observe_outbound
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType

ENTRY=models.ProjectCostEntry.__tablename__
SOURCE=EntityType.PROJECT_ISSUE.value
ENTRY_TYPE=EntityType.PROJECT_COST_ENTRY.value


def _actual(db,scope,entry):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    moves=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=SOURCE,source_id=entry.id).all()
    move=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,source_id=entry.id,
        id=entry.voucher_ref,is_reversal=False,state=AccountMoveState.POSTED).first()
    if (len(moves)!=1 or move is None or entry.source_id!=moves[0].id or move.date_l1!=_day(moves[0].move_date_l1)
        or entry.amount_l1!=moves[0].total_cost_l2):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"项目领用原归集/出库/凭证来源不唯一或金额日期不一致"})
    return moves[0],move


def _prior(cmd,db,scope):
    from services.project_reads import matching_project_issue
    return matching_project_issue(db,scope.account_id,cmd.data)


def _resolve(cmd,db,scope):
    from services.project_reads import get_active_project,issue_inventory_account_code
    data=cmd.data
    existing=_prior(cmd,db,scope)
    slots=frozenset({"entry","stock","voucher"})
    if existing is not None:
        stock,move=_actual(db,scope,existing)
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({move.date_l1}),(),slots,
            proven_replay_refs=(("entry",RowRef(ENTRY,existing.id)),("stock",RowRef("stock_moves",stock.id)),
                ("voucher",RowRef("account_moves",move.id))))
    project=get_active_project(db,scope.account_id,data.project_id)
    product=db.query(models.Product).filter_by(account_id=scope.account_id,id=data.product_id).first()
    if product is None:
        raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":data.product_id})
    if not product.track_inventory_l3:
        raise BusinessError(code=ErrorCode.PROJECT_ISSUE_PRODUCT_INVALID,data={"product_name":product.name,
            "reason_label":"track_inventory=False，无数量账与移动加权成本"})
    code=issue_inventory_account_code(db,scope.account_id,product.id)
    inventory,amount=outbound_permits(db,scope,product,data.quantity,move_date=data.issue_date,source_type=SOURCE,source_slot="entry",stock_slot="stock")
    day=data.issue_date; project_ref=RowRef("projects",project.id)
    permits=[
        WritePermit("issue_entry",ENTRY,Operation.INSERT,WriteRole.FACT,result_slot="entry",
            relation_refs=frozenset({project_ref}),expected_attrs=(("entry_type","issue_materials"),
                ("source_type",SOURCE),("amount_l1",Decimal("0"))),min_count=1,max_count=1),
        WritePermit("bind_issue_source",ENTRY,Operation.UPDATE,WriteRole.FACT,row_slot="entry",
            relation_refs=frozenset({project_ref}),relation_slots=("stock","voucher"),
            fields=frozenset({"amount_l1","source_type","source_id","voucher_ref"}),
            expected_attrs=(("amount_l1",amount),("source_type",SOURCE)),min_count=1,max_count=2),
        WritePermit("issue_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("entry",),expected_attrs=(("entity_type",ENTRY_TYPE),("operation","create")),
            min_count=1,max_count=1)]
    permits.extend(inventory)
    permits.extend(journal_plan(db,scope,day,EntityType.PROJECT_ISSUE,{"amount":amount,"inventory_account_code":code,
        "date":day.isoformat(),"source_model":SOURCE},source_type=SOURCE,source_slot="entry"))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),slots)


def _read_result(cmd,db,result,scope):
    entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=result["entity_id"],
        project_id=cmd.data.project_id,entry_type=ProjectCostEntryType.ISSUE_MATERIALS).first()
    if entry is None:return ()
    stock,move=_actual(db,scope,entry)
    return (ResultProof("entry",RowRef(ENTRY,entry.id),scope,True),
        ResultProof("stock",RowRef("stock_moves",stock.id),scope,True,
            stock.product_id==cmd.data.product_id and stock.quantity_l1==-Decimal(str(cmd.data.quantity))),
        ResultProof("voucher",RowRef("account_moves",move.id),scope,True,move.date_l1==cmd.data.issue_date))


def _observe(db,records,scope):
    stocks=tuple(r for r in records if r.get("table") in ("inventory","stock_moves"))
    common=tuple(r for r in records if r.get("table") not in (ENTRY,"inventory","stock_moves"))
    writes,failures=observe_journal_posting(db,common,scope,
        source_models={SOURCE:(models.ProjectCostEntry,ENTRY)},audit_targets={ENTRY_TYPE:ENTRY})
    sw,sf=observe_outbound(db,stocks,scope,source_type=SOURCE,source_model=models.ProjectCostEntry)
    writes,failures=list(writes)+list(sw),list(failures)+list(sf)
    for record in records:
        if record.get("table")!=ENTRY:continue
        identity,operation=record.get("row_id"),record.get("operation")
        if type(identity) is not int or identity<=0 or operation not in ("insert","update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE",ENTRY));continue
        ref=RowRef(ENTRY,identity); facts=record.get("after",{}); before=record.get("before",{})
        entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=identity).first()
        if entry is None or facts.get("account_id")!=scope.account_id or (operation=="update" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",ENTRY,ref));continue
        project=db.query(models.Project).filter_by(account_id=scope.account_id,id=facts.get("project_id")).first()
        if project is None or project.id!=entry.project_id:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",ENTRY,ref));continue
        stock,voucher=_actual(db,scope,entry)
        related={RowRef("projects",project.id)}
        attrs=(("entry_type",facts.get("entry_type")),("source_type",facts.get("source_type")),
               ("amount_l1",Decimal(str(facts["amount_l1"]))))
        if operation=="update":
            if facts.get("source_id")!=stock.id or ("voucher_ref" in record["changed_fields"] and facts.get("voucher_ref")!=voucher.id):
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",ENTRY,ref));continue
            related.update({RowRef("stock_moves",stock.id),RowRef("account_moves",voucher.id)})
        writes.append(ObservedWrite(ENTRY,ref,Operation(operation),WriteRole.FACT,scope,
            frozenset({voucher.date_l1}),record["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(failures)


PROJECT_ISSUE_IMPACT=ImpactDecl(_resolve,_read_result,_observe,read_prior=lambda cmd,db,scope:_prior(cmd,db,scope) is not None)
