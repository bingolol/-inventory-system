"""Actual per-source inventory adjustment contracts on the common dispatcher."""
from enums import AccountMoveState
from commands.impact_journal import journal_layout_permits, observe_journal_posting, journal_day as _day
from commands.impact_contract import (
    ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from services import inventory_adjustment_source as source
from operation_result import EntityType
from models_finance import AccountMove
from errors import BusinessError,ErrorCode
import models


def _scope_source(db,scope,product,adj,*,preconfirmation=False):
    verify_gl_ownership(db,scope,scope.gl_ledger_id,preconfirmation=preconfirmation)
    stock=source.original(db,scope.account_id,product,adj)
    orig,direction,amount=source.transition(db,scope.gl_ledger_id,stock)
    return stock,orig,direction,amount


def _ledger(db,account):
    from services.general_ledger_identity import get_existing_ledger_id
    ledger=get_existing_ledger_id(db,account)
    if not ledger:raise source.invalid("当前账本永久总账未核")
    return ledger


def stocktake_day(cmd, db):
    return source.parse_inventory_date(cmd.adjust_date, label="盘点实际日期")


def approval_day(cmd, db):
    return source.parse_inventory_date(cmd.approve_date, label="审批实际日期")


def validate_adjust(cmd,db):
    product,_,target,delta,day,_,amount,_,_,code=source.adjust_facts(db,cmd,_ledger(db,cmd.account_id))
    cmd.approval_summary=f"实际盘点 {day}，商品 {product.name} #{product.id}，原量 {target-delta} → {target}，实际估值 {amount}，存货科目 {code}；原因 {cmd.reason}；"+("同时审批："+str(cmd.disposition or ("gain" if delta>0 else "management")) if cmd.approved else "未审批先挂1901")


def _approval_facts(cmd,db,scope,*,preconfirmation=False):
    from policy.business_date import require_business_date_reached
    stock,orig,direction,amount=_scope_source(db,scope,cmd.product_id,cmd.adj_id,preconfirmation=preconfirmation)
    if source.reversal(db,scope.gl_ledger_id,orig):raise source.invalid("原盘点已冲红，不可审批")
    if source.voucher(db,scope.gl_ledger_id,stock.source_id,source.APPROVAL,required=False):
        raise BusinessError(code=ErrorCode.INVENTORY_ADJUSTMENT_ALREADY_APPROVED,data={"adj_id":stock.source_id})
    day=approval_day(cmd,db)
    if day<orig.date_l1:raise source.invalid("实际审批日期不得早于原盘点日期")
    require_business_date_reached(day)
    typ,payload=source.approval_payload(stock.source_id,direction,amount,cmd.disposition,day.isoformat(),cmd.gain_account_code)
    return stock,orig,day,typ,payload


def validate_approve(cmd,db):
    from commands.impact_runtime import actual_auth_scope
    stock,_,day,_,payload=_approval_facts(cmd,db,actual_auth_scope(db,cmd.account_id,write=False),preconfirmation=True)
    cmd.approval_summary=f"原盘点 #{stock.source_id} 商品#{stock.product_id} 实际审批日 {day}，金额 {payload['amount']}，处置 {cmd.disposition}，盘盈科目 {cmd.gain_account_code}"


def validate_approval_child(cmd,db):
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    frame=db.info.get(IMPACT_FRAME_KEY);parent=frame.parent if frame else None
    if parent is None or parent.plan.command_name not in ("AdjustInventory","ApproveInventoryAdjustment"):
        raise source.invalid("必须通过实际批准的盘点或审批父命令")
    p=parent.cmd
    if parent.plan.command_name=="AdjustInventory":
        s=source.original(db,cmd.account_id,cmd.product_id,cmd.adj_id)
        key,fingerprint=source.identity(p)
        if (not p.approved or p.product_id!=cmd.product_id or p.adjust_date!=cmd.approve_date
                or s.adjustment_request_key!=key or s.adjustment_request_fingerprint!=fingerprint
                or cmd.disposition!=(p.disposition or ("gain" if s.quantity_l1>0 else "management"))
                or cmd.gain_account_code!=p.gain_account_code):
            raise source.invalid("子审批与本次已批准的实际盘点原意不同")
    elif (p.product_id,p.adj_id,p.disposition,p.approve_date,p.gain_account_code)!=(
        cmd.product_id,cmd.adj_id,cmd.disposition,cmd.approve_date,cmd.gain_account_code):
        raise source.invalid("子审批与已批准的原调整、日期/处置不同")
    validate_approve(cmd,db)


def _reverse_facts(cmd,db,scope,*,preconfirmation=False):
    stock,orig,_,_=_scope_source(db,scope,cmd.product_id,cmd.adj_id,preconfirmation=preconfirmation)
    if source.reversal(db,scope.gl_ledger_id,orig):
        raise source.invalid("原盘点已冲红，只读核对原次，不重录")
    previous=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=source.SOURCE+"_reversal",
                                                  source_id=stock.source_id).all()
    if previous:raise source.invalid("原盘点存在历史反向库存流水但原凭证状态待核，不重复冲红")
    if stock.unit_cost_l2 is None:raise source.invalid("原盘点实际单位成本缺失")
    inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=stock.product_id).one_or_none()
    if inv is None:raise source.invalid("原盘点当前库存缓存缺失")
    approval=source.voucher(db,scope.gl_ledger_id,stock.source_id,source.APPROVAL,required=False)
    if approval and source.reversal(db,scope.gl_ledger_id,approval):
        raise source.invalid("原审批独立反向状态与原盘点未一致，待核，不重做")
    return stock,orig,approval,inv


def validate_reverse(cmd,db):
    from commands.impact_runtime import actual_auth_scope
    if not cmd.reason or not cmd.reason.strip():raise source.invalid("须明确原盘点冲红原因")
    stock,orig,approval,_=_reverse_facts(cmd,db,actual_auth_scope(db,cmd.account_id,write=False),preconfirmation=True)
    cmd.approval_summary=f"冲红真实原盘点 #{stock.source_id} 商品#{stock.product_id} 原日期 {orig.date_l1}，原数量 {stock.quantity_l1}、金额 {stock.total_cost_l2}，原凭证#{orig.id}"+(f"及原审批#{approval.id}（{approval.date_l1}）" if approval else "，无独立审批凭证")+f"；原因 {cmd.reason}"


def reverse_day(cmd,db):
    if type(cmd).__name__=="ReverseInventoryVoucher":
        move=db.query(AccountMove).filter_by(ledger_id=_ledger(db,cmd.account_id),id=cmd.original_move_id).one_or_none()
        if move is None:raise source.invalid("原盘点指定凭证不属于当前账本")
        return move.date_l1
    return source.original(db,cmd.account_id,cmd.product_id,cmd.adj_id).move_date_l1


def validate_reversal_child(cmd,db):
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    frame=db.info.get(IMPACT_FRAME_KEY);parent=frame.parent if frame else None
    if (parent is None or parent.plan.command_name!="ReverseInventoryAdjustment"
            or (type(cmd).__name__,RowRef("account_moves",cmd.original_move_id)) not in parent.plan.required_child_sources
            or (parent.cmd.product_id,parent.cmd.adj_id)!=(cmd.product_id,cmd.adj_id)):
        raise source.invalid("库存原凭证反向必须由实际原盘点父命令指定")
    stock=source.original(db,cmd.account_id,cmd.product_id,cmd.adj_id)
    move=db.query(AccountMove).filter_by(ledger_id=_ledger(db,cmd.account_id),id=cmd.original_move_id,
                 source_id=stock.source_id,is_reversal=False,state=AccountMoveState.POSTED).one_or_none()
    if move is None or move.source_type not in (source.SOURCE,source.APPROVAL):
        raise source.invalid("指定原凭证与同账真实盘点来源不一致")


def _cache_permits(product,inv,stock_slot):
    pref=RowRef("products",product)
    permits=[]
    if inv is None:
        permits.append(WritePermit("inventory_insert","inventory",Operation.INSERT,WriteRole.DERIVED,
            relation_refs=frozenset({pref}),relation_slots=(stock_slot,),result_slot="inventory",min_count=1,max_count=1))
    permits.append(WritePermit("inventory_update","inventory",Operation.UPDATE,WriteRole.DERIVED,
        row_refs=frozenset({RowRef("inventory",inv.id)}) if inv else frozenset(),relation_refs=frozenset({pref}),
        relation_slots=(stock_slot,),fields=frozenset({"quantity_l4","total_value_l4","average_cost_l4","last_updated"}),
        min_count=1,max_count=1))
    return permits


def _audit(action,stock=None):
    return WritePermit("adjustment_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
        relation_refs=frozenset({RowRef("stock_moves",stock.id)}) if stock else frozenset(),
        relation_slots=() if stock else ("stock",),
        expected_attrs=(("entity_type","inventory" if action=="adjust" else source.SOURCE),("operation",action)),
        min_count=1,max_count=1)


def _old_adjust(cmd,db,scope,*,preconfirmation=False):
    prior=source.replay(db,cmd)
    if prior is None:return None
    stock,move,_,_=_scope_source(db,scope,cmd.product_id,prior.adjustment_id,preconfirmation=preconfirmation)
    return prior,stock,move


def _read_prior(cmd,db,scope):return _old_adjust(cmd,db,scope,preconfirmation=True) is not None


def _adjust_plan(cmd,db,scope):
    prior=_old_adjust(cmd,db,scope)
    slots=frozenset({"stock","voucher","inventory"})
    if prior:
        inv,stock,move=prior
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),slots,
            no_financial_effect_reason="相同首次盘点键和不可变真实原次已生效；返回原库存流水/凭证及当前缓存，不调整",
            proven_replay_refs=(("stock",RowRef("stock_moves",stock.id)),("voucher",RowRef("account_moves",move.id)),
                                 ("inventory",RowRef("inventory",inv.id))))
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    product,inv,target,delta,day,_,amount,adj,identity,code=source.adjust_facts(db,cmd,scope.gl_ledger_id)
    key,fp,_,approved=identity
    typ=EntityType.INVENTORY_GAIN if delta>0 else EntityType.INVENTORY_LOSS
    if approved:
        source.approval_payload(adj,"gain" if delta>0 else "loss",amount,cmd.disposition or ("gain" if delta>0 else "management"),
                          day.isoformat(),cmd.gain_account_code)
    permits=[WritePermit("stock","stock_moves",Operation.INSERT,WriteRole.FACT,result_slot="stock",
        relation_refs=frozenset({RowRef("products",product.id)}),
        expected_attrs=(("source_type",source.SOURCE),("source_id",adj),("quantity_l1",delta),("total_cost_l2",amount),
            ("adjustment_request_key",key),("adjustment_request_fingerprint",fp),("adjustment_target_quantity",target),
            ("adjustment_approved_requested",approved)),min_count=1,max_count=1),_audit("adjust")]
    permits.extend(_cache_permits(product.id,inv,"stock"))
    permits.extend(journal_layout_permits(db,scope,day,financial_type=typ,source_type=source.SOURCE,source_slot="stock",
                                       source_payload={"date":day,"amount":amount,"source_model":source.SOURCE,"source_id":adj,"inventory_account_code":code}))
    children=frozenset({"PostInventoryApproval"}) if approved else frozenset()
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),slots,
        children=children,required_children=children,required_child_counts=(("PostInventoryApproval",1),) if approved else ())


def _read_adjust(cmd,db,result,scope):
    stock,move,_,_=_scope_source(db,scope,cmd.product_id,result.adjustment_id)
    inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=stock.product_id).one()
    key,fp=source.identity(cmd)
    exact=(stock.adjustment_request_key==key and stock.adjustment_request_fingerprint==fp and
          stock.adjustment_target_quantity==cmd.quantity and _day(stock.move_date_l1)==stocktake_day(cmd,db) and
          bool(stock.adjustment_approved_requested)==bool(cmd.approved))
    current=source.receipt(db,scope.account_id,scope.gl_ledger_id,stock)
    if cmd.approved and current["original_receipt"]["approval_voucher_id"] is None:exact=False
    return (ResultProof("stock",RowRef("stock_moves",stock.id),scope,True,exact),
            ResultProof("inventory",RowRef("inventory",inv.id),scope,True,inv.id==result.id),
            ResultProof("voucher",RowRef("account_moves",move.id),scope,True,True))


def _approve_plan(cmd,db,scope):
    stock,_,day,_,_=_approval_facts(cmd,db,scope);ref=RowRef("stock_moves",stock.id)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),(_audit("approve",stock),),
        frozenset({"stock","voucher"}),children=frozenset({"PostInventoryApproval"}),required_children=frozenset({"PostInventoryApproval"}),
        required_child_counts=(("PostInventoryApproval",1),),required_child_sources=(("PostInventoryApproval",ref),),source_refs=frozenset({ref}))


def _post_approval_plan(cmd,db,scope):
    stock,_,day,typ,payload=_approval_facts(cmd,db,scope);ref=RowRef("stock_moves",stock.id)
    permits=journal_layout_permits(db,scope,day,financial_type=typ,source_type=source.APPROVAL,source_slot="stock",source_payload=payload)
    # Each actual journal insert is explicitly related to this original stock row.
    from dataclasses import replace
    permits=tuple(replace(p,relation_refs=p.relation_refs|frozenset({ref})) if p.table=="account_moves" and p.operation is Operation.INSERT else p
                  for p in permits)
    permits=(*permits,WritePermit("child_approval_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),relation_slots=("voucher",),
        expected_attrs=(("entity_type",source.SOURCE),("operation","post_approval")),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),permits,frozenset({"stock","voucher"}),source_refs=frozenset({ref}))


def _read_approval(cmd,db,result,scope):
    stock,_,_,_=_scope_source(db,scope,cmd.product_id,cmd.adj_id)
    move=source.voucher(db,scope.gl_ledger_id,stock.source_id,source.APPROVAL)
    return (ResultProof("stock",RowRef("stock_moves",stock.id),scope,True,True),
            ResultProof("voucher",RowRef("account_moves",move.id),scope,True,
                        move.id==result["move_id"] and move.date_l1==approval_day(cmd,db) and
                        source.reversal(db,scope.gl_ledger_id,move) is None))


def _reverse_plan(cmd,db,scope):
    stock,orig,approval,inv=_reverse_facts(cmd,db,scope)
    ref=RowRef("stock_moves",stock.id);pref=RowRef("products",stock.product_id)
    permits=[_audit("reverse",stock),WritePermit("reverse_stock","stock_moves",Operation.INSERT,WriteRole.FACT,
        result_slot="reverse_stock",relation_refs=frozenset({ref,pref}),
        expected_attrs=(("source_type",source.SOURCE+"_reversal"),("source_id",stock.source_id),
                        ("quantity_l1",-stock.quantity_l1),("total_cost_l2",stock.total_cost_l2)),min_count=1,max_count=1)]
    permits.extend(_cache_permits(stock.product_id,inv,"reverse_stock"))
    originals=([approval,orig] if approval else [orig]);children=frozenset({"ReverseInventoryVoucher"})
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset(m.date_l1 for m in originals),tuple(permits),
        frozenset({"stock","reverse_stock","inventory","voucher"}|({"approval_voucher"} if approval else set())),
        children=children,required_children=children,required_child_counts=(("ReverseInventoryVoucher",len(originals)),),
        required_child_sources=tuple(("ReverseInventoryVoucher",RowRef("account_moves",m.id)) for m in originals),
        source_refs=frozenset({ref}))


def _read_reverse(cmd,db,result,scope):
    stock,orig,_,_=_scope_source(db,scope,cmd.product_id,cmd.adj_id)
    rows=db.query(models.StockMove).filter_by(account_id=scope.account_id,product_id=stock.product_id,
        source_type=source.SOURCE+"_reversal",source_id=stock.source_id).all()
    inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=stock.product_id).one()
    move=source.reversal(db,scope.gl_ledger_id,orig)
    if len(rows)!=1 or move is None:raise source.invalid("实际反向库存或原凭证缺失")
    proofs=[ResultProof("stock",RowRef("stock_moves",stock.id),scope,True,True),
        ResultProof("reverse_stock",RowRef("stock_moves",rows[0].id),scope,True,rows[0].quantity_l1==-stock.quantity_l1 and rows[0].total_cost_l2==stock.total_cost_l2),
        ResultProof("inventory",RowRef("inventory",inv.id),scope,True,True),
        ResultProof("voucher",RowRef("account_moves",move.id),scope,True,move.reversed_entry_id==orig.id and move.date_l1==orig.date_l1)]
    approval=source.voucher(db,scope.gl_ledger_id,stock.source_id,source.APPROVAL,required=False)
    if approval:
        rev=source.reversal(db,scope.gl_ledger_id,approval)
        if not rev:raise source.invalid("实际原审批反向凭证缺失")
        proofs.append(ResultProof("approval_voucher",RowRef("account_moves",rev.id),scope,True,
                                  rev.reversed_entry_id==approval.id and rev.date_l1==approval.date_l1))
    return tuple(proofs)


def _reverse_voucher_plan(cmd,db,scope):
    stock=source.original(db,scope.account_id,cmd.product_id,cmd.adj_id)
    original=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,id=cmd.original_move_id,
                                             source_id=stock.source_id,state=AccountMoveState.POSTED,is_reversal=False).one_or_none()
    if original is None or original.source_type not in (source.SOURCE,source.APPROVAL):
        raise source.invalid("指定原盘点凭证不属于当前原次")
    if source.reversal(db,scope.gl_ledger_id,original):raise source.invalid("原凭证已经反向")
    permits=journal_layout_permits(db,scope,original.date_l1,original=original,source_type=original.source_type,source_slot="stock")
    permits=(*permits,WritePermit("child_reverse_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({RowRef("stock_moves",stock.id)}),relation_slots=("voucher",),
        expected_attrs=(("entity_type",source.SOURCE),("operation","reverse_voucher")),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({original.date_l1}),permits,frozenset({"stock","voucher"}),
        source_refs=frozenset({RowRef("account_moves",original.id)}))


def _read_reverse_voucher(cmd,db,result,scope):
    stock=source.original(db,scope.account_id,cmd.product_id,cmd.adj_id);orig=db.get(AccountMove,cmd.original_move_id)
    move=source.reversal(db,scope.gl_ledger_id,orig)
    if not move:raise source.invalid("原凭证实际冲红缺失")
    return (ResultProof("stock",RowRef("stock_moves",stock.id),scope,True,True),
        ResultProof("voucher",RowRef("account_moves",move.id),scope,True,move.id==result["move_id"] and move.date_l1==orig.date_l1))


def _resolve_journal_source(db,scope,facts,move):
    if move is None or move.ledger_id!=scope.gl_ledger_id or move.source_type not in (source.SOURCE,source.APPROVAL):
        raise source.invalid("盘点凭证真实所属账本未核")
    rows=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=source.SOURCE,
                                            source_id=move.source_id).all()
    if len(rows)!=1:raise source.invalid("盘点凭证原库存流水不唯一")
    return RowRef("stock_moves",source.original(db,scope.account_id,rows[0].product_id,move.source_id).id)


def _observe(db,records,scope):
    own={"stock_moves","inventory","operation_logs"}
    journal=[r for r in records if r["table"] not in own]
    writes,errors=observe_journal_posting(db,journal,scope,source_models={},audit_targets={},source_resolvers={source.SOURCE:_resolve_journal_source,source.APPROVAL:_resolve_journal_source})
    writes,errors=list(writes),list(errors)
    flows=[db.get(models.StockMove,r["row_id"]) for r in records if r["table"]=="stock_moves" and r["operation"]=="insert"]
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"]
        if t not in own:continue
        row=RowRef(t,i);facts=r["after"];attrs=();related=set();dates=frozenset()
        if facts.get("account_id")!=scope.account_id:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        if t=="stock_moves" and op=="insert":
            stock=db.get(models.StockMove,i)
            if stock is None or stock.source_type not in (source.SOURCE,source.SOURCE+"_reversal"):
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            original=source.original(db,scope.account_id,stock.product_id,stock.source_id)
            related={RowRef("products",stock.product_id),RowRef("stock_moves",original.id)}
            attrs=tuple((k,facts.get(k)) for k in ("source_type","source_id","quantity_l1","total_cost_l2","adjustment_request_key",
                       "adjustment_request_fingerprint","adjustment_target_quantity","adjustment_approved_requested"))
            role=WriteRole.FACT;dates=frozenset({_day(stock.move_date_l1)})
        elif t=="inventory" and op in ("insert","update"):
            inv=db.get(models.Inventory,i)
            matches=[s for s in flows if s and s.account_id==scope.account_id and inv and s.product_id==inv.product_id]
            if len(matches)!=1:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            stock=matches[0];role=WriteRole.DERIVED;dates=frozenset({_day(stock.move_date_l1)})
            related={RowRef("products",stock.product_id),RowRef("stock_moves",stock.id)}
        elif t=="operation_logs" and op=="insert":
            log=db.get(models.OperationLog,i)
            if log is None:errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            adj=(log.business_source or {}).get("id") if log.operation=="adjust" and log.entity_type=="inventory" else log.entity_id
            rows=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=source.SOURCE,source_id=adj).all()
            if len(rows)!=1 or (log.operation=="adjust" and rows[0].product_id!=log.entity_id):
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            related={RowRef("stock_moves",rows[0].id)}
            if log.operation in ("post_approval","reverse_voucher"):
                evidence=log.business_source or {};voucher=db.get(AccountMove,evidence.get("voucher_id"))
                if (evidence.get("id")!=adj or evidence.get("model")!=source.SOURCE or voucher is None
                        or voucher.ledger_id!=scope.gl_ledger_id or voucher.source_id!=adj
                        or (log.operation=="post_approval" and (voucher.source_type!=source.APPROVAL or voucher.is_reversal))
                        or (log.operation=="reverse_voucher" and (not voucher.is_reversal or voucher.reversed_entry_id!=evidence.get("original_move_id")))):
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                related.add(RowRef("account_moves",voucher.id))
            attrs=(("entity_type",log.entity_type),("operation",log.operation));role=WriteRole.AUDIT
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


ADJUST_IMPACT=ImpactDecl(_adjust_plan,_read_adjust,_observe,_read_prior)
APPROVE_IMPACT=ImpactDecl(_approve_plan,_read_approval,_observe)
POST_APPROVAL_IMPACT=ImpactDecl(_post_approval_plan,_read_approval,_observe)
REVERSE_IMPACT=ImpactDecl(_reverse_plan,_read_reverse,_observe)
REVERSE_VOUCHER_IMPACT=ImpactDecl(_reverse_voucher_plan,_read_reverse_voucher,_observe)
