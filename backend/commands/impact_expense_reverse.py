"""Expense reversal: real payment children, then original expense + linked advance child."""
from operation_result import EntityType
from commands.impact_journal import journal_layout_permits, journal_day as _day, observe_journal_posting
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import _original, EXPENSE, SOURCE
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from enums import AccountMoveState, OrderCancelCashHandling
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
import models


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _parent_resolve(cmd,db,scope):
    from services.expense_entry import require_expense_reversible
    from services.payable_status import active_payments_for_expense
    from services.order_cancel_guard import require_order_cancel_cash_handling,raise_cancel_blocked,ensure_cash_reversal_periods_open
    expense,_=require_expense_reversible(db,cmd.account_id,cmd.expense_id)
    target=RowRef(EXPENSE,expense.id)
    day=_day(cmd.reversal_date or expense.expense_date_l1)
    if cmd.reversal_date is not None:
        parent=db.info.get(IMPACT_FRAME_KEY)
        if (parent is None or parent.plan.scope!=scope or parent.plan.command_name!="ReverseInvoice"
                or ("ReverseExpense",target) not in parent.plan.required_child_sources
                or day not in parent.plan.fact_dates or day<_day(expense.expense_date_l1)
                or cmd.cash_handling is not None):
            _deny("费用发票反向日期必须来自同账真实红票父事务，不得推测资金")
        invoice=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=parent.cmd.original_invoice_id,
            related_order_type=SOURCE,related_order_id=expense.id).first()
        red=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=parent.cmd.red_invoice_id,
            is_red_invoice=True,related_original_invoice_id=parent.cmd.original_invoice_id).first()
        if (invoice is None or red is None or red.booked_date_l1!=day or
                any(getattr(invoice,key)+getattr(red,key)!=0 for key in
                    ("amount_without_tax_l1","tax_amount_l1","amount_with_tax_l1"))):
            _deny("费用需同账完整原红票及实际记账日，部分折让须使用正式更正")
    children=[("ReverseExpenseSource",RowRef(EXPENSE,expense.id))]
    dates={day}
    if cmd.cash_handling is not None:
        handling=require_order_cancel_cash_handling(cmd.cash_handling)
        related=active_payments_for_expense(db,scope.account_id,expense.id)
        if related:
            if handling!=OrderCancelCashHandling.REFUND:
                raise_cancel_blocked(expense,"费用单","付款",related,order_no=f"#{expense.id}")
            if cmd.operator=="ai":
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":
                    "AI费用红冲不能替用户扩大到现金组合；请经真实网页明确核对付款后逐笔冲销。"})
            ids=[row["id"] for row in related]
            rows=db.query(models.Payment).filter(models.Payment.account_id==scope.account_id,models.Payment.id.in_(ids)).all()
            if len(rows)!=len(ids):_deny("费用原关联付款已变化")
            ensure_cash_reversal_periods_open(db,scope.account_id,rows,"付款","payment_date_l1")
            children.extend(("ReversePayment",RowRef("payments",row.id)) for row in rows)
            dates.update(_day(row.payment_date_l1) for row in rows)
    names=frozenset(name for name,_ in children)
    counts=tuple((name,sum(n==name for n,_ in children)) for name in sorted(names))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset(dates),(),children=names,
        required_children=names,required_child_counts=counts,required_child_sources=tuple(children),source_refs=frozenset({target}))


def _parent_read(cmd,db,result,scope):
    expense=db.query(models.Expense).filter_by(account_id=scope.account_id,id=cmd.expense_id,is_reversed=True).first()
    if expense is None or result["entity_id"]!=expense.id:_deny("费用原红冲回执无真实源")
    move=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=result["data"].get("reversal_voucher_id"),
        source_type=SOURCE,source_id=expense.id,is_reversal=True,state=AccountMoveState.POSTED).first()
    if move is None:_deny("费用原红冲没有实际凭证")
    return ()


def _parent_observe(db,records,scope):
    return (),tuple(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",r.get("table") or "",
                                    detail="parent must not mutate source directly") for r in records)


EXPENSE_REVERSE_IMPACT=ImpactDecl(_parent_resolve,_parent_read,_parent_observe)


def _child_resolve(cmd,db,scope):
    from services.expense_entry import require_expense_reversible
    parent=db.info.get(IMPACT_FRAME_KEY)
    target=RowRef(EXPENSE,cmd.expense_id)
    if parent is None or parent.plan.command_name!="ReverseExpense" or parent.plan.scope!=scope or (
        "ReverseExpenseSource",target) not in parent.plan.required_child_sources:
        _deny("原费用反向子只可由真实授权的费用父命令调用")
    actual_payment_ids = {ref.id for name,ref in parent.plan.required_child_sources if name=="ReversePayment"}
    if set(cmd.reversed_ids)!=actual_payment_ids or len(cmd.reversed_ids)!=len(actual_payment_ids) or cmd.cash_handling!=parent.cmd.cash_handling or cmd.reversal_date!=parent.cmd.reversal_date:
        _deny("费用原反向子回执与父真实确认的付款来源不一致")
    expense,advance=require_expense_reversible(db,cmd.account_id,cmd.expense_id)
    original=_original(db,scope,expense)
    if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=original.id,
        is_reversal=True,state=AccountMoveState.POSTED).first() is not None:
        _deny("原费用当前状态与已有冲红凭证不一致")
    day=_day(cmd.reversal_date or original.date_l1)
    permits=[WritePermit("reverse_expense",EXPENSE,Operation.UPDATE,WriteRole.FACT,
        row_refs=frozenset({target}),relation_slots=("voucher",),
        fields=frozenset({"is_reversed","reversed_at"}),expected_attrs=(("is_reversed",True),),min_count=1,max_count=1),
        WritePermit("expense_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=(EntityType.EXPENSE.value,),expected_attrs=(("entity_type",EXPENSE),("action","update")),
            min_count=0,max_count=1),
        WritePermit("expense_reverse_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=(EntityType.EXPENSE.value,),expected_attrs=(("entity_type",SOURCE),("operation","reverse")),
            min_count=1,max_count=1)]
    permits.extend(journal_layout_permits(db,scope,day,original=original,source_type=SOURCE,source_slot="expense"))
    permits.extend(reversal_settlement_permits(db,scope,original))
    children=()
    if advance is not None and not advance.is_reversed:
        children=(("CloseLinkedAdvance",RowRef("personal_advances",advance.id)),)
    names=frozenset(n for n,_ in children)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),
        frozenset({EntityType.EXPENSE.value,"voucher"}),children=names,required_children=names,
        required_child_counts=tuple((n,1) for n in names),required_child_sources=children,
        source_refs=frozenset({target}))


def _child_result(cmd,db,result,scope):
    _parent_read(cmd,db,result,scope)
    return (ResultProof(EntityType.EXPENSE.value,RowRef(EXPENSE,cmd.expense_id),scope,True),
        ResultProof("voucher",RowRef("account_moves",result["data"]["reversal_voucher_id"]),scope,True))


def _child_observe(db,records,scope):
    common=tuple(r for r in records if r.get("table") not in (EXPENSE,"audit_logs","account_partial_reconciles")
                 and not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,failures=observe_journal_posting(db,common,scope,source_models={SOURCE:(models.Expense,EXPENSE)},
        audit_targets={SOURCE:EXPENSE},partner_models={SOURCE:(models.Expense,EXPENSE)})
    writes,failures=list(writes),list(failures)
    fresh=[r for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(fresh)!=1:return tuple(writes),(*failures,ImpactViolation("UNOBSERVED_WRITE","account_moves"))
    reversal=db.get(AccountMove,fresh[0]["row_id"])
    original=db.get(AccountMove,reversal.reversed_entry_id) if reversal else None
    if original is None or reversal.source_type!=SOURCE or not reversal.is_reversal:
        return tuple(writes),(*failures,ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_moves"))
    sw,sf,_=observe_reversal_settlement(db,records,scope,original,reversal)
    writes.extend(sw);failures.extend(sf)
    for r in records:
        table,identity,operation=r.get("table"),r.get("row_id"),r.get("operation")
        if table not in (EXPENSE,"audit_logs"):continue
        if type(identity) is not int or identity<=0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity);before,after=r.get("before",{}),r.get("after",{});facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        if table==EXPENSE and operation=="update" and identity==reversal.source_id:
            writes.append(ObservedWrite(table,ref,Operation.UPDATE,WriteRole.FACT,scope,frozenset({reversal.date_l1}),
                r["changed_fields"],frozenset({RowRef("account_moves",reversal.id)}),
                attributes=(("is_reversed",facts.get("is_reversed")),)))
        elif table=="audit_logs" and operation=="insert" and (facts.get("entity_type"),facts.get("entity_id"))==(EXPENSE,reversal.source_id):
            writes.append(ObservedWrite(table,ref,Operation.INSERT,WriteRole.AUDIT,scope,
                related=frozenset({RowRef(EXPENSE,reversal.source_id)}),
                attributes=(("entity_type",EXPENSE),("action",facts.get("action")))))
        else:failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref))
    return tuple(writes),tuple(failures)


EXPENSE_REVERSE_SOURCE_IMPACT=ImpactDecl(_child_resolve,_child_result,_child_observe)
