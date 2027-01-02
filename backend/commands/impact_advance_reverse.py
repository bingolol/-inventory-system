"""Independent advance reversal must really undo its own original posted voucher."""
from decimal import Decimal

from enums import AccountMoveState
import models
from domain.ledger_sign import signed_by_side
from account_codes import OTHER_PAYABLES
from commands.impact_advance_create import _target
from commands.impact_journal import journal_layout_permits, journal_day as _day, observe_journal_posting
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from services.personal_advance_link import posted_original_move
from services.advance_reversal_source import validate_advance_reversal

TABLE=models.PersonalAdvance.__tablename__
SOURCE=EntityType.PERSONAL_ADVANCE.value


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _resolve(cmd,db,scope):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    advance=validate_advance_reversal(db,cmd.account_id,cmd.advance_id)
    original=posted_original_move(db,scope.account_id,SOURCE,advance.id)
    if original is None or original.ledger_id!=scope.gl_ledger_id or original.date_l1!=_day(advance.advance_date_l1):
        _deny("垫付原业务缺少真实有效同日凭证，不能关闭明细")
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
        LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(AccountMoveLine.move_id==original.id,
        LedgerAccount.ledger_id==scope.gl_ledger_id,LedgerAccount.code==OTHER_PAYABLES).all()
    credit=sum((signed_by_side(line.debit_l2, line.credit_l2, "credit_net") for line,_ in lines),Decimal("0"))
    if credit!=advance.amount:_deny("垫付原业务金额与实际2241凭证不一致")
    source=_target(db,scope.account_id,advance.settled_entity_type,advance.settled_entity_id) if advance.settled_entity_id is not None else None
    related=frozenset({RowRef(source.__tablename__,source.id)}) if source is not None else frozenset()
    target=RowRef(TABLE,advance.id)
    permits=[
        WritePermit("reverse_advance",TABLE,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({target}),
            relation_refs=related,relation_slots=("voucher",),fields=frozenset({"is_reversed","reversed_at","updated_at"}),
            expected_attrs=(("is_reversed",True),),min_count=1,max_count=1),
        WritePermit("reverse_advance_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("advance",),expected_attrs=(("entity_type",SOURCE),("operation","reverse")),min_count=1,max_count=1)]
    permits.extend(journal_layout_permits(db,scope,original.date_l1,original=original,source_type=SOURCE,source_slot="advance"))
    permits.extend(reversal_settlement_permits(db,scope,original))
    if source is not None and source.__tablename__ in ("expenses","purchase_orders"):
        ref=RowRef(source.__tablename__,source.id)
        fields=frozenset({"payment_status","payment_id"}) if ref.table=="expenses" else frozenset({"payment_status","updated_at"})
        permits.extend((
            WritePermit("payable_cache",ref.table,Operation.UPDATE,WriteRole.SETTLEMENT,row_refs=frozenset({ref}),
                relation_slots=("advance",),fields=fields,min_count=0,max_count=2),
            WritePermit("cache_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
                relation_refs=frozenset({ref}),expected_attrs=(("entity_type",ref.table),("action","update")),
                min_count=0,max_count=2)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({original.date_l1}),tuple(permits),
        frozenset({"advance","voucher"}),source_refs=frozenset({target}))


def _result(cmd,db,result,scope):
    row=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=cmd.advance_id,is_reversed=True).first()
    identity=result["changes"]["reversal_voucher_id"]
    move=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=identity,source_type=SOURCE,source_id=cmd.advance_id,
        is_reversal=True,state=AccountMoveState.POSTED).first()
    return (ResultProof("advance",RowRef(TABLE,cmd.advance_id),scope,row is not None,result["entity_id"]==cmd.advance_id),
            ResultProof("voucher",RowRef("account_moves",identity),scope,move is not None))


def _observe(db,records,scope):
    own={TABLE,"expenses","purchase_orders","audit_logs","account_partial_reconciles"}
    common=tuple(r for r in records if r.get("table") not in own and not (
        r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,failures=observe_journal_posting(db,common,scope,source_models={SOURCE:(models.PersonalAdvance,TABLE)},
        audit_targets={SOURCE:TABLE},partner_models={"supplier":(models.Supplier,"suppliers"),
            "expense":(models.Expense,"expenses"),"fixed_asset":(models.FixedAsset,"fixed_assets")})
    writes,failures=list(writes),list(failures)
    fresh=[r for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(fresh)!=1:return tuple(writes),(*failures,ImpactViolation("UNOBSERVED_WRITE","account_moves"))
    reversal=db.get(AccountMove,fresh[0]["row_id"])
    original=db.get(AccountMove,reversal.reversed_entry_id) if reversal else None
    if original is None or not reversal.is_reversal:
        return tuple(writes),(*failures,ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_moves"))
    sw,sf,_=observe_reversal_settlement(db,records,scope,original,reversal);writes.extend(sw);failures.extend(sf)
    row=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=reversal.source_id).first()
    if row is None:return tuple(writes),(*failures,ImpactViolation("WRONG_LEDGER_OR_IDENTITY",TABLE))
    target=RowRef(TABLE,row.id)
    source=_target(db,scope.account_id,row.settled_entity_type,row.settled_entity_id) if row.settled_entity_id is not None else None
    source_ref=RowRef(source.__tablename__,source.id) if source is not None else None
    for r in records:
        table,identity,operation=r.get("table"),r.get("row_id"),r.get("operation")
        if table not in own or table=="account_partial_reconciles":continue
        if type(identity) is not int or identity<=0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity);before,after=r.get("before",{}),r.get("after",{});facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        dates=frozenset({reversal.date_l1})
        if ref==target and operation=="update":
            rel={RowRef("account_moves",reversal.id)}
            if source_ref is not None:rel.add(source_ref)
            role=WriteRole.FACT;attrs=(("is_reversed",facts.get("is_reversed")),)
        elif ref==source_ref and table in ("expenses","purchase_orders") and operation=="update":
            from services.payable_status import snapshot
            snap=snapshot(db,scope.account_id,row.settled_entity_type,row.settled_entity_id)
            if snap is None or snap["status"]!=facts.get("payment_status"):
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
            rel={target};role=WriteRole.SETTLEMENT;attrs=()
        elif table=="audit_logs" and operation=="insert" and source_ref is not None and (
            facts.get("entity_type"),facts.get("entity_id"))==(source_ref.table,source_ref.id):
            rel={source_ref};role=WriteRole.AUDIT;attrs=(("entity_type",source_ref.table),("action",facts.get("action")));dates=frozenset()
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,dates,r["changed_fields"],
                                    frozenset(rel),attributes=attrs))
    return tuple(writes),tuple(failures)


ADVANCE_REVERSE_IMPACT=ImpactDecl(_resolve,_result,_observe)
