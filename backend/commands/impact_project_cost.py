"""Project cost source ownership, original/fresh journal, labor evidence and bank actuals."""
from dataclasses import replace
from decimal import Decimal

import models
from commands.impact_bank import observe_bank_and_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import journal_plan
from commands.impact_posting_settlement import posting_settlement_permits, observe_posting_settlement
from enums import AccountMoveState, LaborEngagement, ProjectCostChannel, ProjectCostEntryType
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from models_facts import BusinessFactRecord
from operation_result import EntityType

ENTRY=models.ProjectCostEntry.__tablename__
FACT=BusinessFactRecord.__tablename__
SOURCE=EntityType.PROJECT_COST_ENTRY.value


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _source_ref(db,account_id,kind,identity):
    """Actual documented record types. Unknown ownership is never accepted as a source."""
    if kind is None and identity is None:return None
    models_by_type={EntityType.INVOICE.value:models.Invoice,EntityType.PURCHASE_ORDER.value:models.PurchaseOrder,
        EntityType.PERSONAL_ADVANCE.value:models.PersonalAdvance}
    model=models_by_type.get(kind)
    if model is None or type(identity) is not int or identity<=0:
        _deny("项目归集来源类型/标识尚无可核实的真实单据归属，请走对应正式业务入口")
    row=db.query(model).filter_by(account_id=account_id,id=identity).first()
    if row is None:_deny("项目归集引用原单不属于当前账本或不存在")
    return RowRef(model.__tablename__,row.id)


def _partner_ref(db,account_id,data):
    if data.partner_id is None:return None
    models_by_type={"supplier":models.Supplier,"customer":models.Customer}
    model=models_by_type.get(data.partner_type)
    if model is None:
        # The documented owner advance path uses personal_advance_id, not an
        # invented advancer primary key or arbitrary provider identity.
        _deny("项目对手方尚无可核实的本账套主档；个人垫付请走原垫付单")
    row=db.query(model).filter_by(account_id=account_id,id=data.partner_id).first()
    if row is None:_deny("项目对手方不属于当前账本或不存在")
    return RowRef(model.__tablename__,row.id)


def _actual(db,scope,entry):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    linked=entry.source_type==EntityType.PERSONAL_ADVANCE.value
    source=EntityType.PERSONAL_ADVANCE.value if linked else SOURCE
    source_id=entry.source_id if linked else entry.id
    original=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=entry.voucher_ref,
        source_type=source,source_id=source_id,is_reversal=False,state=AccountMoveState.POSTED).first()
    if original is None:
        _deny("项目归集缺少同账套同来源正式凭证")
    advance=None
    if linked:
        advance=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=entry.source_id).first()
        if advance is None or advance.amount!=entry.amount_l1:
            _deny("项目归集原垫付与实际金额/归属不一致")
    bank=db.query(models.BankTransaction).filter_by(account_id=scope.account_id,source_type=SOURCE,
        source_id=entry.id,is_reversed=False).all()
    if len(bank)>1 or (linked and bank):
        _deny("项目归集已有不唯一/重复资金来源")
    labor=db.query(BusinessFactRecord).filter_by(account_id=scope.account_id,subject_type=SOURCE,
        subject_id=entry.id,fact_kind="labor_engagement").first()
    return original,advance,bank[0] if bank else None,labor


def _prior(cmd,db,scope):
    from domain.idempotency_keys import normalize_key
    from services.project_reads import (
        assert_pending_labor_shape, find_idempotent_entry,
        verify_unpaid_outsource_replay, _require_project_cost_channel,
    )
    _require_project_cost_channel(cmd.data)
    assert_pending_labor_shape(cmd.data)
    entry=find_idempotent_entry(db,scope.account_id,normalize_key(cmd.data.idempotency_key))
    if entry is not None:
        verify_unpaid_outsource_replay(db,scope.account_id,cmd.data,entry)
        data=cmd.data
        if entry.project_id!=data.project_id or entry.entry_type!=data.entry_type or (
            data.amount is not None and entry.amount_l1!=data.amount):
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"同键原项目/归集类型或金额与本次不同；不得伪重放新业务"})
    return entry


def _resolve(cmd,db,scope):
    from services.project_reads import prepare_project_cost,project_cost_journal_source,project_bank_actual_amount
    data=cmd.data
    old=_prior(cmd,db,scope)
    if old is not None:
        original,advance,bank,labor=_actual(db,scope,old)
        if original.date_l1!=data.entry_date or (advance is not None and advance.id!=data.personal_advance_id) or (
            advance is None and data.personal_advance_id is not None):
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"同键原实际日期或垫付来源不一致"})
        refs=[("entry",RowRef(ENTRY,old.id)),("voucher",RowRef("account_moves",original.id))]
        if advance is not None:refs.append(("advance",RowRef("personal_advances",advance.id)))
        if bank is not None:refs.append(("bank",RowRef("bank_transactions",bank.id)))
        if labor is not None:refs.append(("labor",RowRef(FACT,labor.id)))
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({original.date_l1}),(),
            frozenset(k for k,_ in refs),proven_replay_refs=tuple(refs))
    prepared=prepare_project_cost(db,cmd.account_id,data)
    project,advance,amount=prepared["project"],prepared["advance"],prepared["amount"]
    source_ref=_source_ref(db,scope.account_id,prepared["source_type"],prepared["source_id"])
    _partner_ref(db,scope.account_id,data)
    related={RowRef("projects",project.id)}
    if source_ref is not None:related.add(source_ref)
    slots={"entry","voucher"}
    day=data.entry_date
    if advance is not None:slots.add("advance")
    attrs=(("entry_type",data.entry_type),("amount_l1",amount),("source_type",prepared["source_type"]),
        ("source_id",prepared["source_id"]),("idempotency_key",prepared["idempotency_key"]))
    permits=[WritePermit("cost_entry",ENTRY,Operation.INSERT,WriteRole.FACT,result_slot="entry",
        relation_refs=frozenset(related),expected_attrs=attrs,min_count=1,max_count=1),
        WritePermit("cost_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("entry",),
            expected_attrs=(("entity_type",SOURCE),("operation","create")),min_count=1,max_count=1)]
    if data.entry_type==ProjectCostEntryType.LABOR:
        slots.add("labor")
        permits.append(WritePermit("labor_evidence",FACT,Operation.INSERT,WriteRole.EVIDENCE,result_slot="labor",
            relation_slots=("entry",),expected_attrs=(("fact_kind","labor_engagement"),
                ("value",prepared["labor_engagement"]),("source_type",data.labor_evidence_source),
                ("source_detail",data.labor_evidence_detail.strip()),("confirmed",prepared["labor_engagement"]!=LaborEngagement.PENDING)),
            min_count=1,max_count=1))
    if advance is None:
        payload=project_cost_journal_source(data,amount,prepared["credit_code"],prepared["withholding"])
        permits.extend(journal_plan(db,scope,day,EntityType.PROJECT_COST_ENTRY,payload,
                                    source_type=SOURCE,source_slot="entry"))
        permits.extend(posting_settlement_permits(db,scope,EntityType.PROJECT_COST_ENTRY,payload,set()))
        permits.append(WritePermit("cost_voucher_bind",ENTRY,Operation.UPDATE,WriteRole.FACT,row_slot="entry",
            relation_slots=("voucher",),fields=frozenset({"voucher_ref"}),min_count=1,max_count=1))
        if data.channel==ProjectCostChannel.BANK:
            from engine_bank import BankEngine
            bank=BankEngine(db,scope.account_id).require_account(data.bank_account_id)
            bank_ref=RowRef("bank_accounts",bank.id)
            actual=project_bank_actual_amount(db,payload)
            slots.add("bank")
            permits.extend((
                WritePermit("actual_bank_cost","bank_transactions",Operation.INSERT,WriteRole.FACT,
                    result_slot="bank",relation_refs=frozenset({bank_ref}),relation_slots=("entry",),
                    expected_attrs=(("source_type",SOURCE),("transaction_type","outflow"),("amount_l1",actual)),
                    min_count=1,max_count=1),
                WritePermit("actual_bank_balance","bank_accounts",Operation.UPDATE,WriteRole.DERIVED,
                    row_refs=frozenset({bank_ref}),relation_slots=("bank",),fields=frozenset({"balance_l4"}),
                    min_count=1,max_count=1)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset(slots))


def _read_result(cmd,db,result,scope):
    entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=result["entity_id"],
        project_id=cmd.data.project_id).first()
    if entry is None:return ()
    original,advance,bank,labor=_actual(db,scope,entry)
    proofs=[ResultProof("entry",RowRef(ENTRY,entry.id),scope,True,Decimal(str(result["data"]["amount"]))==entry.amount_l1),
        ResultProof("voucher",RowRef("account_moves",original.id),scope,True,original.id==result["data"]["voucher_ref"])]
    if advance is not None:proofs.append(ResultProof("advance",RowRef("personal_advances",advance.id),scope,True))
    if bank is not None:proofs.append(ResultProof("bank",RowRef("bank_transactions",bank.id),scope,True))
    if labor is not None:proofs.append(ResultProof("labor",RowRef(FACT,labor.id),scope,True))
    return tuple(proofs)


def _observe(db,records,scope):
    common=tuple(r for r in records if r.get("table") not in (ENTRY,FACT,"account_partial_reconciles")
        and not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,failures=observe_bank_and_journal_posting(db,common,scope,source_models={SOURCE:(models.ProjectCostEntry,ENTRY)},
        audit_targets={SOURCE:ENTRY},partner_models={"supplier":(models.Supplier,"suppliers"),
            "customer":(models.Customer,"customers")})
    writes,failures=list(writes),list(failures)
    fresh=[r for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(fresh)==1:
        move=db.get(AccountMove,fresh[0]["row_id"])
        sw,sf,_=observe_posting_settlement(db,records,scope,move)
        writes.extend(sw);failures.extend(sf)
    elif any(r.get("table")=="account_partial_reconciles" or (r.get("table")=="account_move_lines" and r.get("operation")=="update") for r in records):
        failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_partial_reconciles"))
    banks={r["row_id"]:r["after"] for r in records if r.get("table")=="bank_transactions" and r.get("operation")=="insert"}
    for index,write in enumerate(writes):
        if write.table!="bank_transactions":continue
        facts=banks.get(write.row.id,{})
        entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=facts.get("source_id")).first()
        if entry is None or facts.get("source_type")!=SOURCE:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",write.table,write.row));continue
        attrs=(("source_type",SOURCE),("transaction_type",facts.get("transaction_type")),
               ("amount_l1",Decimal(str(facts["amount_l1"]))))
        writes[index]=replace(write,related=write.related|{RowRef(ENTRY,entry.id)},attributes=attrs)
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if table not in (ENTRY,FACT):continue
        if type(identity) is not int or identity<=0 or operation not in ("insert","update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity);facts=record.get("after",{});before=record.get("before",{})
        if facts.get("account_id")!=scope.account_id or (operation=="update" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        if table==ENTRY:
            entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=identity).first()
            project=db.query(models.Project).filter_by(account_id=scope.account_id,id=facts.get("project_id")).first()
            if entry is None or project is None:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
            original,advance,_,_=_actual(db,scope,entry);related={RowRef("projects",project.id)}
            source_ref=_source_ref(db,scope.account_id,facts.get("source_type"),facts.get("source_id"))
            if source_ref is not None:related.add(source_ref)
            if operation=="update":
                if facts.get("voucher_ref")!=original.id:
                    failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
                related.add(RowRef("account_moves",original.id))
            attrs=tuple((k,facts.get(k)) for k in ("entry_type","source_type","source_id","idempotency_key"))
            attrs+=(("amount_l1",Decimal(str(facts["amount_l1"]))),)
            role=WriteRole.FACT; dates=frozenset({original.date_l1})
        elif operation=="insert" and facts.get("subject_type")==SOURCE and facts.get("fact_kind")=="labor_engagement":
            target=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,id=facts.get("subject_id")).first()
            if target is None:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
            related={RowRef(ENTRY,target.id)};role=WriteRole.EVIDENCE;dates=frozenset()
            attrs=tuple((k,facts.get(k)) for k in ("fact_kind","value","source_type","source_detail","confirmed"))
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,dates,record["changed_fields"],
            frozenset(related),attributes=attrs))
    return tuple(writes),tuple(failures)


PROJECT_COST_IMPACT=ImpactDecl(_resolve,_read_result,_observe,read_prior=lambda cmd,db,scope:_prior(cmd,db,scope) is not None)
