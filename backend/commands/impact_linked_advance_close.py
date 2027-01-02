"""Internal source-driven advance closure. It is never an externally callable shortcut."""
from decimal import Decimal
from datetime import datetime

from enums import AccountMoveState
import models
from domain.ledger_sign import signed_by_side
from account_codes import OTHER_PAYABLES
from commands.impact_journal import journal_layout_permits, journal_day as _day, observe_journal_posting
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType

ADVANCE=models.PersonalAdvance.__tablename__
OWN_SOURCE=EntityType.PERSONAL_ADVANCE.value


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _origin(cmd, db, scope):
    from services.personal_advance_link import LINKED_EXPENSE_TYPE, LINKED_PURCHASE_TYPE, LINKED_ASSET_TYPE
    from commands.impact_runtime import verify_gl_ownership
    types={
        LINKED_EXPENSE_TYPE:(models.Expense, (EntityType.EXPENSE.value,)),
        LINKED_PURCHASE_TYPE:(models.PurchaseOrder,(EntityType.PURCHASE_ORDER.value,)),
        LINKED_ASSET_TYPE:(models.FixedAsset,(EntityType.FIXED_ASSET.value,EntityType.FIXED_ASSET_PURCHASE.value)),
    }
    if cmd.source_kind not in types:
        _deny("该源不允许内部垫付关账")
    model,source_types=types[cmd.source_kind]
    target=RowRef(ADVANCE,cmd.advance_id)
    source=RowRef(model.__tablename__,cmd.source_id)
    parent=db.info.get(IMPACT_FRAME_KEY)
    if parent is None or parent.plan.scope!=scope or parent.plan.kind is not ImpactKind.REVERSAL:
        _deny("关联垫付关账只能由真实原业务反向子事务调用")
    if ("CloseLinkedAdvance",target) not in parent.plan.required_child_sources:
        _deny("父业务未声明本笔真实垫付关账目标")
    parent_sources=parent.plan.source_refs
    if source not in parent_sources:
        # Invoice-origin reverse must resolve the actual linked original, not an arbitrary invoice.
        invoices=[ref for ref in parent_sources if ref.table==models.Invoice.__tablename__]
        linked=False
        for ref in invoices:
            invoice=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=ref.id).first()
            if invoice is not None and (
                cmd.source_kind==LINKED_PURCHASE_TYPE and invoice.related_order_type==EntityType.PURCHASE_ORDER.value
                and invoice.related_order_id==source.id or
                cmd.source_kind==LINKED_ASSET_TYPE and getattr(invoice,"fixed_asset_id",None)==source.id):
                linked=True
        if not linked:
            _deny("父业务真实来源与待关账垫付来源不同")
    origin=db.query(model).filter_by(account_id=scope.account_id,id=source.id).first()
    advance=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=target.id,
        settled_entity_type=cmd.source_kind,settled_entity_id=cmd.source_id).first()
    if origin is None or advance is None or advance.is_reversed:
        _deny("原业务/垫付关联不存在或已关闭")
    duplicate=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,
        settled_entity_type=cmd.source_kind,settled_entity_id=cmd.source_id,is_reversed=False).all()
    if len(duplicate)!=1:
        _deny("原业务垫付来源不唯一")
    active=db.query(models.PersonalAdvanceRepaymentAllocation.id).filter_by(
        account_id=scope.account_id,advance_id=advance.id,is_reversed=False).first()
    if active is not None:
        _deny("该原垫付仍有实际未冲销偿还，不得关闭")
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    own=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=OWN_SOURCE,
        source_id=advance.id,is_reversal=False,state=AccountMoveState.POSTED).all()
    if len(own)>1:
        _deny("垫付自有原凭证不唯一")
    if own:
        move=own[0]
        if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=move.id,
            is_reversal=True,state=AccountMoveState.POSTED).first() is not None:
            _deny("垫付状态未关闭但自有凭证已冲红，须先核查")
    else:
        move=None
    if (cmd.source_kind!=LINKED_PURCHASE_TYPE or origin.payment_method=="private_advance") and move is not None:
        _deny("由原业务直接承载的垫付出现自有凭证，不能按同一业务重复冲")
    if cmd.source_kind==LINKED_PURCHASE_TYPE and origin.payment_method!="private_advance" and move is None:
        _deny("公司采购单独代付缺少真实自有垫付凭证")
    if move is None:
        base=db.query(AccountMove).filter(AccountMove.ledger_id==scope.gl_ledger_id,
            AccountMove.source_type.in_(source_types),AccountMove.source_id==source.id,
            AccountMove.is_reversal.is_(False),AccountMove.state=="posted").all()
        if len(base)!=1:
            _deny("原业务未有唯一正式采购/费用凭证")
        basis=base[0]
    else:
        basis=move
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
        LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id==basis.id,LedgerAccount.ledger_id==scope.gl_ledger_id,
        LedgerAccount.code==OTHER_PAYABLES).all()
    credit=sum((signed_by_side(line.debit_l2, line.credit_l2, "credit_net") for line,_ in lines),Decimal("0"))
    advance_amount=advance.amount_l2 if advance.amount_l2 is not None else advance.amount_l1
    actual_advance_day = _day(advance.advance_date_l1)
    # Existing purchase-link semantics allow a known later actual payment date;
    # do not overwrite it with the purchase voucher day. Self-posted advance,
    # expense and asset links require the original identical accounting date.
    date_valid = (actual_advance_day >= basis.date_l1 if move is None and cmd.source_kind==LINKED_PURCHASE_TYPE
                  else actual_advance_day == basis.date_l1)
    if advance_amount is None or credit!=advance_amount or not date_valid:
        _deny("垫付原有日期、金额与2241凭证依据不一致")
    effective = _day(cmd.effective_date) if cmd.effective_date is not None else actual_advance_day
    if cmd.effective_date is not None:
        if effective not in parent.plan.fact_dates or effective < actual_advance_day:
            _deny("关联垫付关闭日须是父事务实际反向日期且不早于垫付")
        if move is None:
            actual_reversal=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,
                reversed_entry_id=basis.id,is_reversal=True,state=AccountMoveState.POSTED).all()
            if len(actual_reversal)!=1 or actual_reversal[0].date_l1!=effective:
                _deny("关联垫付关闭日与原业务实际反向凭证不一致")
    return advance,source,move,effective


def _resolve(cmd,db,scope):
    advance,source,move,day=_origin(cmd,db,scope)
    target=RowRef(ADVANCE,advance.id)
    slots={"advance"}
    permits=[WritePermit("close_active_advance",ADVANCE,Operation.UPDATE,WriteRole.FACT,
        row_refs=frozenset({target}),relation_refs=frozenset({source}),
        fields=frozenset({"is_reversed","reversed_at","updated_at"}),
        expected_attrs=(("is_reversed",True),),min_count=1,max_count=1),
        WritePermit("close_advance_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("advance",),expected_attrs=(("entity_type",OWN_SOURCE),("operation","reverse")),
            min_count=1,max_count=1)]
    if move is not None:
        slots.add("voucher")
        permits.extend(journal_layout_permits(db,scope,day,original=move,source_type=OWN_SOURCE,source_slot="advance"))
        permits.extend(reversal_settlement_permits(db,scope,move))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),
        frozenset(slots),source_refs=frozenset({target}))


def _read_result(cmd,db,result,scope):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    row=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=cmd.advance_id,
        settled_entity_type=cmd.source_kind,settled_entity_id=cmd.source_id).first()
    proofs=[ResultProof("advance",RowRef(ADVANCE,cmd.advance_id),scope,row is not None,
        row is not None and row.is_reversed and result["advance_id"]==row.id)]
    if result["voucher_id"] is not None:
        move=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=result["voucher_id"],
            source_type=OWN_SOURCE,source_id=cmd.advance_id,is_reversal=True,state=AccountMoveState.POSTED).first()
        proofs.append(ResultProof("voucher",RowRef("account_moves",result["voucher_id"]),scope,move is not None))
    return tuple(proofs)


def _observe(db,records,scope):
    common=tuple(r for r in records if r.get("table") not in (ADVANCE,"account_partial_reconciles")
        and not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,failures=observe_journal_posting(db,common,scope,
        source_models={OWN_SOURCE:(models.PersonalAdvance,ADVANCE)},audit_targets={OWN_SOURCE:ADVANCE})
    writes,failures=list(writes),list(failures)
    fresh=[r for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(fresh)==1:
        reversal=db.get(AccountMove,fresh[0]["row_id"])
        original=db.get(AccountMove,reversal.reversed_entry_id) if reversal else None
        if original is None or not reversal.is_reversal:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_moves"))
        else:
            sw,sf,_=observe_reversal_settlement(db,records,scope,original,reversal)
            writes.extend(sw);failures.extend(sf)
    elif any(r.get("table")=="account_partial_reconciles" or (r.get("table")=="account_move_lines" and r.get("operation")=="update") for r in records):
        failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_partial_reconciles"))
    models_by_type={"expense_direct":models.Expense,"purchase_order":models.PurchaseOrder,"fixed_asset":models.FixedAsset}
    for record in records:
        if record.get("table")!=ADVANCE:continue
        identity,operation=record.get("row_id"),record.get("operation")
        if type(identity) is not int or identity<=0 or operation!="update":
            failures.append(ImpactViolation("UNOBSERVED_WRITE",ADVANCE));continue
        ref=RowRef(ADVANCE,identity); facts=record.get("after",{});before=record.get("before",{})
        if facts.get("account_id")!=scope.account_id or before.get("account_id")!=scope.account_id:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",ADVANCE,ref));continue
        model=models_by_type.get(facts.get("settled_entity_type"))
        origin=db.query(model).filter_by(account_id=scope.account_id,id=facts.get("settled_entity_id")).first() if model else None
        if origin is None:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",ADVANCE,ref));continue
        day=_day(facts["advance_date_l1"])
        if len(fresh)==1 and reversal is not None:
            day=reversal.date_l1
        elif len(fresh)==0:
            source_types={"expense_direct":(EntityType.EXPENSE.value,),"purchase_order":(EntityType.PURCHASE_ORDER.value,),
                          "fixed_asset":(EntityType.FIXED_ASSET.value,EntityType.FIXED_ASSET_PURCHASE.value)}[facts["settled_entity_type"]]
            reversals=db.query(AccountMove).filter(AccountMove.ledger_id==scope.gl_ledger_id,
                AccountMove.source_type.in_(source_types),AccountMove.source_id==origin.id,
                AccountMove.is_reversal.is_(True),AccountMove.state=="posted").all()
            if len(reversals)==1 and reversals[0].date_l1>=day:
                day=reversals[0].date_l1
        writes.append(ObservedWrite(ADVANCE,ref,Operation.UPDATE,WriteRole.FACT,scope,
            frozenset({day}),record["changed_fields"],
            frozenset({RowRef(model.__tablename__,origin.id)}),attributes=(("is_reversed",facts.get("is_reversed")),)))
    return tuple(writes),tuple(failures)


LINKED_ADVANCE_CLOSE_IMPACT=ImpactDecl(_resolve,_read_result,_observe)


def actual_close(cmd,db):
    # This resolver runs after the child impact frame was opened; validate against
    # the real parent retained by the child frame, without manipulating frame state.
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.parent is None or frame.plan.command_name!="CloseLinkedAdvance":
        _deny("不得直接执行内部垫付关账")
    scope=frame.plan.scope
    row=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=cmd.advance_id,
        settled_entity_type=cmd.source_kind,settled_entity_id=cmd.source_id,is_reversed=False).first()
    if row is None:_deny("待关闭原垫付已变动")
    if "voucher" in frame.plan.result_slots:
        from finance_integration import reverse_journal
        move=reverse_journal(db,scope.account_id,OWN_SOURCE,row.id,reversal_date=cmd.effective_date)
        if move is None:_deny("未真正冲回自有垫付凭证")
        voucher_id=move.id
    else:
        voucher_id=None
    row.is_reversed=True;row.reversed_at=datetime.now()
    db.flush()
    return {"advance_id":row.id,"voucher_id":voucher_id}
