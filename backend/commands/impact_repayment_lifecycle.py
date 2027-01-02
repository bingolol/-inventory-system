"""Common source and actual effects for repayment, allocation and true reversals."""
from collections import Counter
from dataclasses import replace
from enums import AccountMoveState
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole
from commands.impact_journal import journal_layout_permits, journal_day as _day
from commands.impact_bank import observe_bank_and_journal_posting
from commands.impact_cash_reverse import reversal_settlement_permits,observe_reversal_settlement
from domain.ledger_sign import signed_by_side
from errors import BusinessError,ErrorCode
from lineage import reads
from models import PersonalAdvance,PersonalAdvanceRepayment as Repayment,PersonalAdvanceRepaymentAllocation as Allocation,BankTransaction
from models_finance import AccountMove,AccountMoveLine,LedgerAccount
from operation_result import EntityType
from account_codes import BANK_DEPOSITS,OTHER_PAYABLES
from services.accounting_periods import get_ledger
from services.repayment_facts import (
    active_allocated_for_advance, advance_repayment_status,
    repayment_allocation_status, repayment_unallocated_total, require_repayment_bank,
    validate_direct_repayment_amount,
)
from utils import get_or_404
from utils.price import zero_if_absent

RP=Repayment.__tablename__; PA=PersonalAdvance.__tablename__; AL=Allocation.__tablename__
KIND=EntityType.PERSONAL_ADVANCE_REPAYMENT.value; GL_KIND=EntityType.PERSONAL_ADVANCE_REPAY.value


def _bad(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _owned(db,model,account_id,identity):
    row=db.query(model).filter_by(account_id=account_id,id=identity).first()
    if row is None:_bad("偿还、分配或垫付原单不属于当前账本")
    return row


def _verify_advance_facts(row):
    if row.advance_date_l1 is None or row.amount is None or row.amount<=0:_bad("垫付单真实日期或金额待核")
    return row


def _advance(db,account_id,identity):
    # Persisted provenance references must still fail as corruption, not as a
    # caller-selectable missing document.
    return _verify_advance_facts(_owned(db,PersonalAdvance,account_id,identity))


def _original(db,account_id,r,*,allow_reversed=False):
    from services.bank_source import original_bank_move
    ledger=get_ledger(db,account_id)
    tx=_owned(db,BankTransaction,account_id,r.bank_transaction_id)
    if (not ledger or not r.repayment_date_l1 or r.amount_l1<=0 or tx.amount_l1!=r.amount_l1
            or tx.bank_account_id!=r.bank_account_id or _day(tx.transaction_date_l1)!=_day(r.repayment_date_l1)
            or tx.transaction_type!="outflow"):_bad("偿还实际资金事实不一致")
    if r.advance_id is not None:
        if tx.source_type!=KIND or tx.source_id!=r.id:_bad("直接偿还缺确切原支出来源")
    elif tx.source_type is not None or tx.source_id is not None:
        _bad("待分配偿还并非独立原银行流水")
    if original_bank_move(db,tx) is not None:_bad("原银行流水已有另一凭证，不允许重复认领")
    originals=db.query(AccountMove).filter_by(ledger_id=ledger.id,source_type=GL_KIND,source_id=r.id,state=AccountMoveState.POSTED,is_reversal=False).all()
    if len(originals)!=1 or originals[0].date_l1!=_day(r.repayment_date_l1):_bad("未找到唯一同账实际偿还凭证")
    move=originals[0]
    lines=db.query(AccountMoveLine,LedgerAccount.code).join(LedgerAccount,AccountMoveLine.ledger_account_id==LedgerAccount.id).filter(AccountMoveLine.move_id==move.id,LedgerAccount.ledger_id==ledger.id).all()
    if (len(lines)!=2 or sum(signed_by_side(line.debit_l2, line.credit_l2, "net") for line,code in lines if code.startswith(OTHER_PAYABLES))!=r.amount_l1
            or sum(signed_by_side(line.debit_l2, line.credit_l2, "net") for line,code in lines if code.startswith(BANK_DEPOSITS))!=-r.amount_l1):_bad("原偿还凭证实际金额或科目与银行支出不符")
    if not allow_reversed:
        if r.is_reversed:
            # 正常已冲红不等于损坏数据。仅在真实反向凭证、原资金和分配状态
            # 均可复核时返回既有业务拒绝；缺证或坏链仍按数据完整性保护拒绝。
            _,_,valid=_reversal_evidence(db,account_id,r,tx,move)
            if valid:
                raise BusinessError(code=ErrorCode.REPAYMENT_ALREADY_REVERSED,data={"repayment_id":r.id})
            _bad("原偿还冲红状态与真实反向凭证或资金事实不一致")
        if tx.is_reversed or db.query(AccountMove.id).filter_by(ledger_id=ledger.id,reversed_entry_id=move.id,state=AccountMoveState.POSTED).first():
            _bad("原偿还或资金已冲红，不能再改")
    return r,tx,move


def _active_allocations(db,account_id,r):
    rows=db.query(Allocation).filter_by(account_id=account_id,repayment_id=r.id,is_reversed=False).all()
    for a in rows:
        _advance(db,account_id,a.advance_id)
        if a.source_type!=KIND or a.source_id!=r.id or a.amount_l1<=0:_bad("原偿还分配明细来源不一致")
    return rows


@reads(PersonalAdvance.paid_amount_l4)
def _actual_cache(db,advance):
    """Actual derived receipt verification; expected paid independently from allocations."""
    paid=active_allocated_for_advance(db,advance.account_id,advance.id)
    return advance.paid_amount_l4==paid and advance.repayment_status==advance_repayment_status(advance.amount,paid)


def _repayment_cache(db,r):
    return r.allocation_status==repayment_allocation_status(repayment_unallocated_total(db,r))


def direct_source(cmd,db):
    advance=_advance(db,cmd.account_id,cmd.advance_id)
    if advance.is_reversed:_bad("原垫付已冲红，不可偿还")
    bank=require_repayment_bank(db,cmd.account_id,cmd.data.bank_account_id)
    if cmd.data.repayment_date<_day(advance.advance_date_l1):_bad("实际偿还日期不得早于垫付日期")
    validate_direct_repayment_amount(db, advance, cmd.data.amount)
    return advance,bank


def _cache_permit(ref):
    return WritePermit(f"advance_cache_{ref.id}",PA,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({ref}),
        fields=frozenset({"paid_amount_l4","repayment_status"}),max_count=1)


def _repayment_status_permit(ref=None):
    return WritePermit("repayment_status",RP,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({ref}) if ref else frozenset(),
        row_slot=None if ref else "repayment",fields=frozenset({"allocation_status"}),max_count=1)


def _allocation_insert(advance,amount):
    return WritePermit(f"assignment_{advance.id}",AL,Operation.INSERT,WriteRole.SETTLEMENT,relation_refs=frozenset({RowRef(PA,advance.id)}),
        relation_slots=("repayment",),expected_attrs=(("amount",amount),("is_reversed",False)),min_count=1,max_count=1)


def _audit():
    return WritePermit("operation_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("repayment",),min_count=1,max_count=1)


def _direct_plan(cmd,db,scope):
    prior=verified_direct_repayment_replay(cmd,db,scope)
    if prior is not None:
        _,r,tx,move=prior
        refs=(("repayment",RowRef(RP,r.id)),("bank_transaction",RowRef("bank_transactions",tx.id)),("voucher",RowRef("account_moves",move.id)))
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({cmd.data.repayment_date}),(),frozenset(dict(refs)),proven_replay_refs=refs)
    advance,bank=direct_source(cmd,db);a=RowRef(PA,advance.id);b=RowRef("bank_accounts",bank.id);day=cmd.data.repayment_date
    permits=[WritePermit("repayment_fact",RP,Operation.INSERT,WriteRole.FACT,result_slot="repayment",relation_refs=frozenset({a,b}),
        expected_attrs=(("amount",cmd.data.amount),("is_reversed",False)),min_count=1,max_count=1),
        WritePermit("bank_fact","bank_transactions",Operation.INSERT,WriteRole.FACT,result_slot="bank_transaction",relation_refs=frozenset({b}),relation_slots=("repayment",),min_count=1,max_count=1),
        WritePermit("bank_cache",b.table,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({b}),relation_slots=("bank_transaction",),fields=frozenset({"balance_l4"}),min_count=1,max_count=1),
        WritePermit("repayment_bank_link",RP,Operation.UPDATE,WriteRole.FACT,row_slot="repayment",relation_slots=("bank_transaction",),fields=frozenset({"bank_transaction_id"}),min_count=1,max_count=1),
        _allocation_insert(advance,cmd.data.amount),_cache_permit(a),_repayment_status_permit(),_audit()]
    permits.extend(journal_layout_permits(db,scope,day,financial_type=EntityType.PERSONAL_ADVANCE_REPAYMENT,source_type=GL_KIND,source_slot="repayment",
        source_payload={"amount":cmd.data.amount,"bank_account_id":bank.id,"partner_id":None,"partner_type":"advancer"}))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset({"repayment","bank_transaction","voucher"}),source_refs=frozenset({a}))


def _direct_origin_allocations(db, repayment):
    """Original full-amount assignment history for an explicitly anchored repayment.

    The direct-repayment command writes this relation together with the actual
    bank outflow and journal. A reversed allocation remains historical
    evidence; an unrelated advance with the same name or amount does not.
    """
    return db.query(Allocation).filter_by(
        account_id=repayment.account_id, repayment_id=repayment.id,
        advance_id=repayment.advance_id, source_id=repayment.id,
        source_type=KIND, amount_l1=repayment.amount_l1,
    ).all()


def _direct_evidence(cmd,db,result,scope):
    r,tx,move=_original(db,scope.account_id,_owned(db,Repayment,scope.account_id,result["entity_id"]),allow_reversed=True)
    advance=_advance(db,scope.account_id,cmd.advance_id)
    original_alloc=_direct_origin_allocations(db,r)
    valid=bool(r.advance_id==advance.id and r.amount_l1==cmd.data.amount and _day(r.repayment_date_l1)==cmd.data.repayment_date and len(original_alloc)>=1 and _actual_cache(db,advance) and _repayment_cache(db,r))
    return r,tx,move,valid


def verified_direct_repayment_replay(cmd,db,scope=None):
    """The original receipt must pass the same actual evidence checks in preview and posting."""
    prior=cmd.replay_if_already_applied(db)
    if prior is None:
        return None
    if scope is None:
        from commands.impact_runtime import actual_auth_scope
        scope=actual_auth_scope(db,cmd.account_id,write=False)
    r,tx,move,valid=_direct_evidence(cmd,db,prior,scope)
    if not valid:
        _bad("原偿还实际分配、往来或派生余额待核，本次未新增、未修改")
    return prior,r,tx,move


def _direct_result(cmd,db,result,scope):
    r,tx,move,valid=_direct_evidence(cmd,db,result,scope)
    return tuple(ResultProof(slot,RowRef(table,identity),scope,True,verified=valid) for slot,table,identity in (("repayment",RP,r.id),("bank_transaction","bank_transactions",tx.id),("voucher","account_moves",move.id)))


def require_unique_allocation_targets(db,account_id,repayment_id,items):
    seen=set()
    for item in items:
        if item.advance_id in seen:
            # Resolve only this requested target under the same account. A
            # duplicate request is not evidence that an active allocation exists.
            advance=get_or_404(db,PersonalAdvance,item.advance_id,account_id)
            raise BusinessError(code=ErrorCode.ALLOCATION_DUPLICATE,
                data={"reason_code":"within_request","repayment_id":repayment_id,
                      "advance_id":advance.id,"advance_no":advance.advance_no},
                ai_instruction="STOP_RETRYING. 本次请求重复填写同一垫付单，请将金额合并为一行后再提交。")
        seen.add(item.advance_id)


def _require_direct_assignment_origin(db, repayment, items, existing):
    """Do not reinterpret a direct payment to a different original advance.

    An unallocated bank payment has no original advance anchor. The current
    schema does not prove its real recipient,代理收款 or multi-advance assignment;
    that separate evidence workflow must not be simulated using a name or the
    prior allocation rows. This gate therefore proves the direct case only.
    """
    if repayment.advance_id is None:
        return
    anchor = _advance(db, repayment.account_id, repayment.advance_id)
    history = _direct_origin_allocations(db, repayment)
    if not any(row.is_reversed is True or row.is_reversed is False for row in history):
        _bad("直接偿还缺原垫付单的完整原次分配证据，不能新增或改挂归属")
    if any(row.advance_id != anchor.id for row in existing):
        _bad("直接偿还已有冲突分配归属；保留历史，须先核实并撤销错误分配")
    for advance, _amount in items:
        if advance.id != anchor.id:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
                "details": "直接偿还的原银行支出已锚定原垫付单；其他垫付单的收款责任证据未核实，不得转挂。",
                "reason_code": "original_repayment_anchor_mismatch",
                "repayment_id": repayment.id, "original_advance_id": anchor.id,
                "requested_advance_id": advance.id,
            }, ai_instruction="STOP_RETRYING. 核对原偿还及实际收款人，不凭姓名、金额或原分配猜测。")


def allocation_source(cmd,db):
    allocating=type(cmd).__name__=="AllocateRepayment"
    # Explicit user-selected IDs share the existing account-scoped 404 rule.
    # Nested physical bank/voucher/allocation links below still use _owned, so
    # a damaged persisted source remains DATA_INTEGRITY_ERROR, never a mere typo.
    repayment=(get_or_404(db,Repayment,cmd.repayment_id,cmd.account_id) if allocating
               else _owned(db,Repayment,cmd.account_id,cmd.repayment_id))
    r,tx,move=_original(db,cmd.account_id,repayment)
    existing=_active_allocations(db,cmd.account_id,r)
    if allocating:
        require_unique_allocation_targets(db,cmd.account_id,r.id,cmd.data.allocations)
        if any(i.amount<=0 for i in cmd.data.allocations):_bad("分配金额必须大于零")
        items=[(_verify_advance_facts(get_or_404(db,PersonalAdvance,i.advance_id,cmd.account_id)),i.amount)
               for i in cmd.data.allocations]
        _require_direct_assignment_origin(db, r, items, existing)
        for advance,_ in items:
            if advance.is_reversed is None:_bad("垫付原单状态未核实，不得分配")
            if advance.is_reversed:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                    data={"details":f"垫付单 #{advance.id}（{advance.advance_no}）已冲红，不可接受分配"},
                    ai_instruction="STOP_RETRYING. 请改选未冲红的真实垫付单。")
            if _day(advance.advance_date_l1)>_day(r.repayment_date_l1):
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                    data={"details":f"垫付单 #{advance.id} 的实际垫付日期晚于本次真实偿还日期，不可分配"})
        return r,items,None
    allocation=_owned(db,Allocation,cmd.account_id,cmd.allocation_id)
    if allocation.repayment_id!=r.id or allocation not in existing:_bad("原分配不属于当前有效偿还")
    return r,[(_advance(db,cmd.account_id,allocation.advance_id),allocation.amount_l1)],allocation


def allocation_days(cmd,db):
    r,items,_=allocation_source(cmd,db)
    return (_day(r.repayment_date_l1),*(_day(a.advance_date_l1) for a,_ in items))


def _allocate_plan(cmd,db,scope):
    r,items,allocation=allocation_source(cmd,db);ref=RowRef(RP,r.id); permits=[_repayment_status_permit(ref),_audit()]
    for a,amount in items:
        permits.append(_cache_permit(RowRef(PA,a.id)))
        if allocation is None:permits.append(_allocation_insert(a,amount))
        else:permits.append(WritePermit("reverse_assignment",AL,Operation.UPDATE,WriteRole.SETTLEMENT,row_refs=frozenset({RowRef(AL,allocation.id)}),
            relation_slots=("repayment",),relation_refs=frozenset({RowRef(PA,a.id)}),fields=frozenset({"is_reversed","reversed_at"}),expected_attrs=(("is_reversed",True),),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING if allocation is None else ImpactKind.REVERSAL,
        frozenset(allocation_days(cmd,db)),tuple(permits),frozenset({"repayment"}))


def _allocate_result(cmd,db,result,scope):
    r=_owned(db,Repayment,scope.account_id,cmd.repayment_id);valid=_repayment_cache(db,r)
    if type(cmd).__name__=="AllocateRepayment":
        rows=result["data"]["allocations"]
        actual=[_owned(db,Allocation,scope.account_id,a["id"]) for a in rows]
        valid=valid and {(a.advance_id,a.amount_l1) for a in actual}=={(a.advance_id,a.amount) for a in cmd.data.allocations} and len(actual)==len(cmd.data.allocations)
        valid=valid and all(a.repayment_id==r.id and not a.is_reversed and a.source_type==KIND and a.source_id==r.id and _actual_cache(db,_advance(db,scope.account_id,a.advance_id)) for a in actual)
    else:
        a=_owned(db,Allocation,scope.account_id,cmd.allocation_id)
        valid=valid and a.repayment_id==r.id and a.is_reversed and _actual_cache(db,_advance(db,scope.account_id,a.advance_id))
    return (ResultProof("repayment",RowRef(RP,r.id),scope,True,verified=valid),)


def reversal_source(cmd,db):
    r,tx,move=_original(db,cmd.account_id,_owned(db,Repayment,cmd.account_id,cmd.repayment_id))
    rows=_active_allocations(db,cmd.account_id,r)
    if type(cmd).__name__=="ReversePersonalAdvanceRepayment":
        if r.advance_id is None:_bad("这笔是认领既有银行流出的待分配偿还；只能撤销认定，不能反向资金")
        if cmd.advance_id!=r.advance_id and not any(a.advance_id==cmd.advance_id for a in rows):_bad("偿还不属于指定垫付单")
    elif r.advance_id is not None:_bad("直接偿还必须按原资金正式整笔冲红")
    return r,tx,move,rows


def _reverse_plan(cmd,db,scope):
    r,tx,move,rows=reversal_source(cmd,db); root=RowRef(RP,r.id); day=_day(r.repayment_date_l1)
    slots={"repayment","voucher"};permits=[WritePermit("reverse_repayment",RP,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({root}),
        fields=frozenset({"is_reversed","reversed_at"}),expected_attrs=(("is_reversed",True),),min_count=1,max_count=1),_repayment_status_permit(root),_audit()]
    # status may physically flush in the same update as reversal; canonical handler flushes the status separately.
    if r.advance_id is not None:
        slots.add("bank_transaction");bank=RowRef("bank_accounts",tx.bank_account_id);original=RowRef("bank_transactions",tx.id)
        permits.extend((WritePermit("mark_original_bank",original.table,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({original}),fields=frozenset({"is_reversed","reversed_at"}),min_count=1,max_count=1),
            WritePermit("mirror_bank",original.table,Operation.INSERT,WriteRole.FACT,result_slot="bank_transaction",relation_refs=frozenset({bank,original}),min_count=1,max_count=1),
            WritePermit("bank_cache",bank.table,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({bank}),relation_slots=("bank_transaction",),fields=frozenset({"balance_l4"}),min_count=1,max_count=1)))
    advances={a.advance_id for a in rows}
    if r.advance_id is not None:advances.add(r.advance_id)
    for identity in advances:permits.append(_cache_permit(RowRef(PA,identity)))
    for a in rows:permits.append(WritePermit(f"reverse_allocation_{a.id}",AL,Operation.UPDATE,WriteRole.SETTLEMENT,row_refs=frozenset({RowRef(AL,a.id)}),
        relation_slots=("repayment",),relation_refs=frozenset({RowRef(PA,a.advance_id)}),fields=frozenset({"is_reversed","reversed_at"}),expected_attrs=(("is_reversed",True),),min_count=1,max_count=1))
    permits.extend(journal_layout_permits(db,scope,day,original=move,source_type=GL_KIND,source_slot="repayment"))
    permits.extend(reversal_settlement_permits(db,scope,move))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),frozenset(slots),source_refs=frozenset({root}))


def _reversal_evidence(db,account_id,r,tx,move):
    """Shared real readback for fresh reversal and already-reversed rejection."""
    reversals=db.query(AccountMove).filter_by(ledger_id=move.ledger_id,reversed_entry_id=move.id,state=AccountMoveState.POSTED).all()
    if len(reversals)!=1:_bad("偿还红冲实际凭证不唯一")
    reverse=reversals[0]
    valid=(r.is_reversed and reverse.is_reversal and reverse.source_type==move.source_type
           and reverse.source_id==move.source_id and reverse.date_l1==move.date_l1
           and not _active_allocations(db,account_id,r) and _repayment_cache(db,r))
    # Exact counterpart account/partner and mirrored debit/credit, not just a flag
    # or a matching amount. A-class debit/credit missing side explicitly means 0,
    # identical to the actual journal reversal builder's zero_if_absent rule.
    expected=Counter((line.ledger_account_id,line.partner_id,line.partner_type,
                      zero_if_absent(line.credit_l2),zero_if_absent(line.debit_l2))
                     for line in db.query(AccountMoveLine).filter_by(move_id=move.id))
    actual=Counter((line.ledger_account_id,line.partner_id,line.partner_type,
                    zero_if_absent(line.debit_l2),zero_if_absent(line.credit_l2))
                   for line in db.query(AccountMoveLine).filter_by(move_id=reverse.id))
    valid=valid and expected==actual
    mirrors=db.query(BankTransaction).filter_by(account_id=account_id,source_type=EntityType.REVERSAL.value,source_id=tx.id,is_reversed=False).all()
    mirror=None
    if r.advance_id is not None:
        if len(mirrors)!=1:_bad("原直接偿还银行镜像不唯一")
        mirror=mirrors[0]
        valid=valid and tx.is_reversed and mirror.bank_account_id==tx.bank_account_id and mirror.amount_l1==tx.amount_l1 and mirror.transaction_type=="inflow" and _day(mirror.transaction_date_l1)==_day(tx.transaction_date_l1)
    else:valid=valid and not tx.is_reversed and not mirrors
    return reverse,mirror,valid


def _reverse_result(cmd,db,result,scope):
    r,tx,move=_original(db,scope.account_id,_owned(db,Repayment,scope.account_id,cmd.repayment_id),allow_reversed=True)
    if move.ledger_id!=scope.gl_ledger_id:_bad("偿还凭证不属于当前总账")
    reverse,mirror,valid=_reversal_evidence(db,scope.account_id,r,tx,move)
    entries=[("repayment",RP,r.id),("voucher","account_moves",reverse.id)]
    if mirror is not None:entries.append(("bank_transaction","bank_transactions",mirror.id))
    return tuple(ResultProof(slot,RowRef(table,identity),scope,True,verified=valid) for slot,table,identity in entries)


def _observe(db,records,scope,mode):
    if not records:return (),()
    roots={r["row_id"] for r in records if r.get("table")==RP}
    roots.update((r.get("after") or r.get("before") or {}).get("repayment_id") for r in records if r.get("table")==AL)
    roots.update((r.get("after") or {}).get("entity_id") for r in records if r.get("table")=="operation_logs" and (r.get("after") or {}).get("entity_type")==KIND)
    if len(roots)!=1:return (), (ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",detail="repayment root not unique"),)
    root_id=next(iter(roots));r,tx,move=_original(db,scope.account_id,_owned(db,Repayment,scope.account_id,root_id),allow_reversed=True)
    root=RowRef(RP,r.id);txref=RowRef("bank_transactions",tx.id);day=_day(r.repayment_date_l1)
    shared=tuple(x for x in records if x.get("table") not in {RP,PA,AL} and not(x.get("table")=="bank_transactions" and x.get("operation")=="update") and not(x.get("table")=="account_partial_reconciles" or x.get("table")=="account_move_lines" and x.get("operation")=="update"))
    ws,es=map(list,observe_bank_and_journal_posting(db,shared,scope,source_models={GL_KIND:(Repayment,RP)},audit_targets={KIND:RP}))
    if mode=="reverse":
        revs=[db.get(AccountMove,x["row_id"]) for x in records if x.get("table")=="account_moves" and x.get("operation")=="insert"]
        if len(revs)!=1 or not revs[0] or revs[0].reversed_entry_id!=move.id:return (), (ImpactViolation("UNOBSERVED_WRITE",detail="repayment reversal voucher missing"),)
        sw,se,_=observe_reversal_settlement(db,records,scope,move,revs[0]);ws.extend(sw);es.extend(se)
    elif any(x.get("table")=="account_partial_reconciles" or x.get("table")=="account_move_lines" and x.get("operation")=="update" for x in records):
        es.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",detail="unexpected posting settlement"))
    for ix,w in enumerate(ws):
        if w.table=="bank_transactions" and w.operation is Operation.INSERT:
            bank_tx=db.get(BankTransaction,w.row.id)
            if mode=="direct" and bank_tx.id==tx.id and bank_tx.source_type==KIND and bank_tx.source_id==r.id:ws[ix]=replace(w,related=w.related|{root})
            elif mode=="reverse" and bank_tx.source_type==EntityType.REVERSAL.value and bank_tx.source_id==tx.id:ws[ix]=replace(w,related=w.related|{txref})
            else:es.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",w.table,w.row))
    for x in records:
        table,identity,op=x.get("table"),x.get("row_id"),x.get("operation")
        if x in shared or table=="account_partial_reconciles" or (table=="account_move_lines" and op=="update"):continue
        if type(identity) is not int or identity<=0 or op not in ("insert","update"):
            es.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        after=x.get("after",{});before=x.get("before",{});row=RowRef(table,identity);related=set();attrs=();role=WriteRole.FACT;dates={day}
        if after.get("account_id")!=scope.account_id or (op=="update" and before.get("account_id")!=scope.account_id):
            es.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        if row==root:
            attrs=(("amount",after.get("amount_l1")),("is_reversed",after.get("is_reversed")))
            if op=="insert":related.update({RowRef(PA,r.advance_id),RowRef("bank_accounts",r.bank_account_id)})
            elif x["changed_fields"]==frozenset({"allocation_status"}):role=WriteRole.DERIVED
            elif "bank_transaction_id" in x["changed_fields"]:related.add(txref)
        elif table==AL:
            a=_owned(db,Allocation,scope.account_id,identity)
            if a.repayment_id!=r.id or a.source_type!=KIND or a.source_id!=r.id:
                es.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            adv=_advance(db,scope.account_id,a.advance_id);role=WriteRole.SETTLEMENT;related.update({root,RowRef(PA,adv.id)});attrs=(("amount",after.get("amount_l1")),("is_reversed",after.get("is_reversed")))
            if mode=="allocation":dates.add(_day(adv.advance_date_l1))
        elif table==PA:
            adv=_advance(db,scope.account_id,identity);role=WriteRole.DERIVED
            if not _actual_cache(db,adv):es.append(ImpactViolation("UNOBSERVED_WRITE",table,row,detail="advance derived status disagrees with active allocation facts"))
            if mode=="allocation":dates.add(_day(adv.advance_date_l1))
        elif row==txref and mode=="reverse":pass
        else:es.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        ws.append(ObservedWrite(table,row,Operation(op),role,scope,frozenset(dates),x["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(ws),tuple(es)


DIRECT_REPAYMENT_IMPACT=ImpactDecl(_direct_plan,_direct_result,lambda db,r,s:_observe(db,r,s,"direct"),read_prior=lambda cmd,db,scope:cmd.replay_if_already_applied(db) is not None)
ALLOCATION_IMPACT=ImpactDecl(_allocate_plan,_allocate_result,lambda db,r,s:_observe(db,r,s,"allocation"))
REVERSE_REPAYMENT_IMPACT=ImpactDecl(_reverse_plan,_reverse_result,lambda db,r,s:_observe(db,r,s,"reverse"))
