"""Expense creation: original payable facts, actual linked advance and journal source."""
from datetime import datetime
from decimal import Decimal

from enums import AccountMoveState
import models
from commands.impact_journal import journal_day as _day, journal_scope_permits, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType

EXPENSE = models.Expense.__tablename__
ADVANCE = models.PersonalAdvance.__tablename__
SOURCE = EntityType.EXPENSE.value


def journal_plan(db, scope, day, move_type, payload, *, source_type, source_slot, partner_slots=None, built_layout=None):
    from commands.impact_runtime import verify_gl_ownership
    from services.journal_layout import JournalLayoutBuilder
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    engine = JournalLayoutBuilder(db)
    lines, journal, _ = built_layout if built_layout is not None else engine.build(move_type, payload)
    account_ids = [engine.account_id(scope.gl_ledger_id, line["account_code"]) for line in lines]
    layout = tuple((account_id, line.get("partner_id"), line.get("partner_type"))
                   for account_id,line in zip(account_ids,lines))
    return journal_scope_permits(db, scope, day, move_type, journal, account_ids,
        source_type=source_type, source_slot=source_slot, line_layout=layout, line_partner_slots=partner_slots,
        line_amounts=tuple((line["debit"], line["credit"]) for line in lines))


def linked_advance_permits(db, scope, *, source_slot, amount, name, code, link_type):
    seq_period = str(datetime.now().year)
    seq = db.query(models.DocumentSequence).filter_by(account_id=scope.account_id, doc_type="PA",
        period_key=seq_period).one_or_none()
    return [
        WritePermit("new_linked_advance", ADVANCE, Operation.INSERT, WriteRole.FACT,
            result_slot="advance", relation_slots=(source_slot,), expected_attrs=(("amount_l2", amount),
                ("advancer_name", name.strip()[:100]), ("debit_account_code",code),
                ("settled_entity_type",link_type),("paid_amount_l4",Decimal("0")),("repayment_status","unpaid")),
            min_count=1,max_count=1),
        WritePermit("advance_sequence", "document_sequences", Operation.UPDATE if seq else Operation.INSERT,
            WriteRole.DERIVED,row_refs=frozenset({RowRef("document_sequences",seq.id)}) if seq else frozenset(),
            relation_slots=("advance",),fields=frozenset({"last_number","updated_at"}),
            expected_attrs=(("doc_type","PA"),("period_key",seq_period)),min_count=1,max_count=1),
    ]


def _prior(cmd, db, scope):
    from services.expense_entry import find_replayed_expense
    return find_replayed_expense(db,scope.account_id,cmd.expense)


def _original(db,scope,expense):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    rows=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,source_id=expense.id,
        is_reversal=False,state=AccountMoveState.POSTED).all()
    if len(rows)!=1 or expense.expense_date_l1 is None or rows[0].date_l1!=_day(expense.expense_date_l1):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"费用原单缺少唯一同账同日正式凭证"})
    return rows[0]


def _resolve(cmd, db, scope):
    from services.expense_entry import expense_journal_source, validate_expense_entry
    from services.personal_advance_link import get_linked_expense_advance, LINKED_EXPENSE_TYPE
    existing = _prior(cmd,db,scope)
    if existing is not None:
        original=_original(db,scope,existing)
        refs=[(EntityType.EXPENSE.value,RowRef(EXPENSE,existing.id)),("voucher",RowRef("account_moves",original.id))]
        linked=get_linked_expense_advance(db,scope.account_id,existing.id)
        if linked is not None:
            refs.append(("advance",RowRef(ADVANCE,linked.id)))
        if existing.payment_method=="private_advance" and linked is None:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"个人垫付费用缺失真实原关联"})
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({_day(existing.expense_date_l1)}),
            (),frozenset(key for key,_ in refs),proven_replay_refs=tuple(refs))
    data=cmd.expense
    validate_expense_entry(db,scope.account_id,data)
    day=_day(data.expense_date)
    private=data.payment_method=="private_advance"
    slots={EntityType.EXPENSE.value,"voucher"}
    attrs=(("category",data.category),("functional_category",data.functional_category),
           ("amount_l1",Decimal(str(data.amount))),("payment_method",data.payment_method),
           ("description",data.description),("image_url",data.image_url or ""),
           ("request_id",(data.request_id or "").strip() or None),("is_reversed",False))
    permits=[WritePermit("expense_fact",EXPENSE,Operation.INSERT,WriteRole.FACT,result_slot="expense",
        expected_attrs=attrs,min_count=1,max_count=1),
        WritePermit("expense_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=(EntityType.EXPENSE.value,),
            expected_attrs=(("entity_type",SOURCE),("operation","create")),min_count=1,max_count=1),
        WritePermit("new_expense_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=(EntityType.EXPENSE.value,),expected_attrs=(("entity_type",EXPENSE),("action","create")),
            min_count=1,max_count=1)]
    payload=expense_journal_source(data)
    permits.extend(journal_plan(db,scope,day,EntityType.EXPENSE,payload,source_type=SOURCE,
                                source_slot="expense",partner_slots={SOURCE:"expense"}))
    if private:
        slots.add("advance")
        permits.extend(linked_advance_permits(db,scope,source_slot="expense",amount=Decimal(str(data.amount)),
            name=data.advancer_name,code=payload["expense_account_code"],link_type=LINKED_EXPENSE_TYPE))
        permits.extend((
            WritePermit("expense_paid_cache",EXPENSE,Operation.UPDATE,WriteRole.SETTLEMENT,row_slot="expense",
                relation_slots=("advance",),fields=frozenset({"payment_status","payment_id"}),min_count=0,max_count=1),
            WritePermit("updated_expense_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
                relation_slots=(EntityType.EXPENSE.value,),expected_attrs=(("entity_type",EXPENSE),("action","update")),
                min_count=0,max_count=1)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset(slots))


def _read_result(cmd,db,result,scope):
    from services.personal_advance_link import get_linked_expense_advance
    identity=result["entity_id"]
    row=db.query(models.Expense).filter_by(account_id=scope.account_id,id=identity).first()
    proofs=[ResultProof(EntityType.EXPENSE.value,RowRef(EXPENSE,identity),scope,row is not None)]
    if row is None:return tuple(proofs)
    move=_original(db,scope,row)
    proofs.append(ResultProof("voucher",RowRef("account_moves",move.id),scope,True))
    advance=get_linked_expense_advance(db,scope.account_id,row.id)
    if advance is not None:
        proofs.append(ResultProof("advance",RowRef(ADVANCE,advance.id),scope,True,
            result["changes"].get("advance_id")==advance.id and advance.amount_l2==row.amount_l1 and
            _day(advance.advance_date_l1)==_day(row.expense_date_l1)))
    return tuple(proofs)


def observe_linked_sources(db, records, scope, *, origin_table, origin_model, source_type, link_type,
                           origin_date, origin_role=WriteRole.FACT, partner_type=None):
    """Actual source/linked-advance/audit graph; never infer origin from equal amounts."""
    own={origin_table,ADVANCE,"document_sequences","audit_logs"}
    common=tuple(r for r in records if r.get("table") not in own)
    writes, failures=observe_journal_posting(db,common,scope,
        source_models={source_type:(origin_model,origin_table)},audit_targets={source_type:origin_table},
        partner_models={partner_type:(origin_model,origin_table)} if partner_type else None)
    writes,failures=list(writes),list(failures)
    advances=[r for r in records if r.get("table")==ADVANCE and r.get("operation")=="insert"]
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if table not in own:continue
        if type(identity) is not int or identity<=0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity); before,after=record.get("before",{}),record.get("after",{}); facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        related=set(); role=origin_role
        if table==origin_table:
            day=_day(facts[origin_date]); attrs=dict(facts)
            if attrs.get("amount_l1") is not None:attrs["amount_l1"]=Decimal(str(attrs["amount_l1"]))
            if operation=="update" and origin_table==EXPENSE:
                linked=[a for a in advances if a.get("after",{}).get("settled_entity_type")==link_type and
                         a.get("after",{}).get("settled_entity_id")==identity]
                if len(linked)!=1:
                    failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
                related.add(RowRef(ADVANCE,linked[0]["row_id"]));role=WriteRole.SETTLEMENT
        elif table==ADVANCE and operation=="insert":
            day=_day(facts["advance_date_l1"]); attrs=dict(facts)
            owner=db.query(origin_model).filter_by(account_id=scope.account_id,id=facts.get("settled_entity_id")).first()
            if owner is None or facts.get("settled_entity_type")!=link_type:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
            related.add(RowRef(origin_table,owner.id))
            for key in ("amount_l2","paid_amount_l4"):attrs[key]=Decimal(str(attrs[key]))
        elif table=="document_sequences" and operation in ("insert","update"):
            matches=[a for a in advances if a.get("after",{}).get("advance_no")==
                f"PA-{facts.get('period_key')}-{facts.get('last_number',0):04d}"]
            if facts.get("doc_type")!="PA" or len(matches)!=1:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
            related.add(RowRef(ADVANCE,matches[0]["row_id"]));day=_day(matches[0]["after"]["advance_date_l1"])
            attrs={"doc_type":facts["doc_type"],"period_key":facts["period_key"]};role=WriteRole.DERIVED
        elif table=="audit_logs" and operation=="insert" and facts.get("entity_type")==origin_table:
            target=facts.get("entity_id")
            if type(target) is not int or target<=0:
                failures.append(ImpactViolation("UNOBSERVED_WRITE",table,ref));continue
            related.add(RowRef(origin_table,target));day=None;role=WriteRole.AUDIT
            attrs={"entity_type":origin_table,"action":facts.get("action")}
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,
            frozenset({day}) if day else frozenset(),record["changed_fields"],frozenset(related),attributes=tuple(attrs.items())))
    return tuple(writes),tuple(failures)


def _observe(db,records,scope):
    from services.personal_advance_link import LINKED_EXPENSE_TYPE
    return observe_linked_sources(db,records,scope,origin_table=EXPENSE,origin_model=models.Expense,
        source_type=SOURCE,link_type=LINKED_EXPENSE_TYPE,origin_date="expense_date_l1",partner_type=SOURCE)


EXPENSE_IMPACT=ImpactDecl(_resolve,_read_result,_observe,read_prior=lambda cmd,db,scope:_prior(cmd,db,scope) is not None)
