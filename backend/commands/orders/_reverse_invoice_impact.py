"""Canonical reversal of a real red invoice; finance effects are actual scoped children."""
from hashlib import sha256
import json
from decimal import Decimal
import models
from commands.impact_journal import journal_day as _day, journal_layout_permits, observe_journal_posting
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole
from commands.impact_runtime import verify_gl_ownership
from enums import (AccountMoveState, CHANGE_TYPES_NEEDING_CHANGE_DATE, INVOICE_CHANGE_TYPE_VALUES,
                   InvoiceChangeType, OrderStatus, WHOLE_INVOICE_CORRECTION_CHANGE_TYPES)
from errors import BusinessError,ErrorCode
from models_finance import AccountMove
from operation_result import EntityType
from services.red_invoice import red_covers_original, require_red_invoice_order_link, sale_original_cost, certified_review_evidence, require_certified_review_facts
from services.invoice_source import resolve_invoice_source_link


def _bad(detail):return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":detail})


def _actual(db,account,original_id,red_id):
    original=db.query(models.Invoice).filter_by(account_id=account,id=original_id,is_red_invoice=False).one_or_none()
    red=db.query(models.Invoice).filter_by(account_id=account,id=red_id,is_red_invoice=True).one_or_none()
    if original is None or red is None or red.related_original_invoice_id!=original.id or red.direction!=original.direction:
        raise _bad("同账原蓝票、实际红票及方向未唯一核实")
    require_red_invoice_order_link(original,red.related_order_type,red.related_order_id)
    if red.issue_date_l1 is None or original.issue_date_l1 is None or _day(red.issue_date_l1)<_day(original.issue_date_l1):
        raise _bad("实际红票开票日不得早于原蓝票")
    if any(getattr(red,f) is None or getattr(original,f) is None for f in ("amount_without_tax_l1","tax_amount_l1","amount_with_tax_l1")) or red.amount_with_tax_l1>=0:
        raise _bad("实际原蓝红票价税金额缺失或方向不符")
    if red.review_status_l1=="pending":raise BusinessError(ErrorCode.RED_INVOICE_REVIEW_REQUIRED,data={"invoice_no":red.invoice_no,"reason":red.review_reason_l1})
    return original,red


def _request(cmd):
    return sha256(json.dumps({"original_invoice_id":cmd.original_invoice_id,"red_invoice_id":cmd.red_invoice_id,
        "reason":cmd.reason,"cash_handling":cmd.cash_handling or "reject"},ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def _old(cmd,db):
    original,red=_actual(db,cmd.account_id,cmd.original_invoice_id,cmd.red_invoice_id)
    if red.booked_date_l1 is None:return None
    logs=db.query(models.OperationLog).filter_by(account_id=cmd.account_id,entity_type=EntityType.INVOICE.value,
        entity_id=original.id,operation="reverse").all()
    exact=[l for l in logs if (l.business_source or {}).get("red_invoice_id")==red.id]
    if len(exact)!=1 or (exact[0].business_source or {}).get("fingerprint")!=_request(cmd):
        raise BusinessError(ErrorCode.DUPLICATE_ENTRY,data={"details":"原红票已入账；首次范围或摘要与本次不符或历史未核，只读原票，不再冲销",
            "original_invoice_id":original.id,"red_invoice_id":red.id})
    return {"original_invoice":original,"red_invoice":red,"cascade":["该确切原红票原次已完成，返回原状态，不重复冲红"]}


def replay_reverse_invoice(cmd,db):return _old(cmd,db)


def _facts(db,account,cmd,*,preview=False,preconfirmation=False):
    from commands.impact_runtime import actual_auth_scope
    from services.order_cancel_guard import active_receipts_for_sale,active_payments_for_purchase
    scope=actual_auth_scope(db,account,write=False)
    if preview:
        from ledger_authority import require_authorized_ledger, require_gl_ledger_owner
        authority=require_authorized_ledger(db,account_id=account)
        require_gl_ledger_owner(db,authority,scope.gl_ledger_id)
    else:
        verify_gl_ownership(db,scope,scope.gl_ledger_id,preconfirmation=preconfirmation)
    old,red=_actual(db,account,cmd.original_invoice_id,cmd.red_invoice_id)
    day=_day(red.issue_date_l1)
    from policy.business_date import require_business_date_reached
    require_business_date_reached(day)
    if red.booked_date_l1 is not None or old.is_reversed:raise _bad("原票已经正式冲红或该红票原次已处理")
    if old.direction=="in" and old.certification_status_l3=="certified":
        certified_review_evidence(db,scope,red)
        require_certified_review_facts(db,account,red)
    if not cmd.reason or not cmd.reason.strip():raise _bad("实际红票冲红原因须明确")
    change=red.change_type_l1
    if change not in INVOICE_CHANGE_TYPE_VALUES:raise _bad("红票业务变更性质未核")
    if change in CHANGE_TYPES_NEEDING_CHANGE_DATE and (red.change_date_l1 is None or _day(red.change_date_l1)>day):
        raise _bad("实物退货/折让必须有不晚于实际红票记账日的明确发生日期")
    order=resolve_invoice_source_link(db,scope.account_id,old.related_order_type,old.related_order_id)
    if order and old.related_order_type in (EntityType.SALE_ORDER.value,EntityType.PURCHASE_ORDER.value):
        order_day=_day(order.sale_date_l1 if old.related_order_type=="sale_order" else order.purchase_date_l1)
        if day<order_day or (red.original_business_date_l1 and _day(red.original_business_date_l1)!=order_day) or (
            red.change_date_l1 and _day(red.change_date_l1)<order_day):
            raise _bad("实际红票记账日/变更日/原业务日与原购销单不一致")
    full=red_covers_original(db,old,include_unbooked_id=red.id)
    older=db.query(models.Invoice.id).filter(models.Invoice.account_id==account,models.Invoice.related_original_invoice_id==old.id,
        models.Invoice.id!=red.id,models.Invoice.booked_date_l1.isnot(None)).first()
    single_full=full and not older and all(abs(getattr(red,f))==abs(getattr(old,f)) for f in (
        "amount_with_tax_l1","amount_without_tax_l1","tax_amount_l1"))
    children=[]
    if order is None:
        if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.INVOICE.value,source_id=old.id,state=AccountMoveState.POSTED).first():
            raise _bad("旧独立发票有实际财务凭证但原业务来源未核，不自动权宜冲回")
    elif old.related_order_type in (EntityType.SALE_ORDER.value,EntityType.PURCHASE_ORDER.value):
        if order.status==OrderStatus.CANCELLED:
            orig=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=old.related_order_type,
                  source_id=order.id,is_reversal=False,state=AccountMoveState.POSTED).all()
            if len(orig)!=1 or db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,
                reversed_entry_id=orig[0].id,is_reversal=True,state=AccountMoveState.POSTED).count()!=1:
                raise _bad("原单虽取消但实际原凭证及唯一反向未核")
            if old.related_order_type=="purchase_order":
                from services.purchase_effective_basis import _active_supplement
                if _active_supplement(db,account,scope.gl_ledger_id,order,None):
                    raise _bad("原采购已取消却仍有实际补票成本税额凭证，须先核对原链")
            if not single_full:raise _bad("取消原单后有部分或累计未核红票，待核，不能重复冲库存")
        elif order.status!=OrderStatus.COMPLETED:
            raise _bad("关联订单并非真实已入账，不能伪造原财务冲红")
        else:
            active_advance=None
            if old.related_order_type=="purchase_order":
                from services.personal_advance_link import require_purchase_advance_source
                active_advance=require_purchase_advance_source(db,account,order)
            from services.purchase_effective_basis import _active_supplement
            active_supplement=_active_supplement(db,account,scope.gl_ledger_id,order,None) if old.related_order_type=="purchase_order" else None
            has_prior_return=db.query(models.ReturnAllocation.id).filter_by(account_id=account,order_type=old.related_order_type,order_id=order.id).first()
            exact_rows=bool(red.items) and {i.product_id:abs(i.quantity_l1) for i in red.items}=={i.product_id:i.quantity_l1 for i in order.items} and len(red.items)==len(order.items)
            whole_original=single_full and not has_prior_return and not active_supplement and (
                not red.items and change in WHOLE_INVOICE_CORRECTION_CHANGE_TYPES or exact_rows and active_advance is not None and change!=InvoiceChangeType.ALLOWANCE)
            if active_advance and red.items and not whole_original:
                raise _bad("带原个人垫付的采购须明确完整实际原凭证冲回及责任处理；部分/累计或另有补票调整不能自动关整笔垫付")
            if red.items and not whole_original:
                if cmd.cash_handling=="refund":
                    raise _bad("按行退货/折让不自动退款；真实资金请另按确切银行原单和实际退款事实处理")
                children.append(("PostRedInvoiceAdjustment",RowRef("invoices",old.id)))
                children.append(("PostRedInvoiceAdjustment",RowRef("invoices",red.id)))
                children.append(("PostRedInvoiceAdjustment",RowRef(order.__tablename__,order.id)))
            elif whole_original:
                # 整单取消是原凭证的镜像反向，必须满足 AS-15。异日退货需按确切票行独立入账。
                if day != order_day:
                    if not red.items:
                        raise _bad("红票日期与原单日期不同，缺少原发票行，不能直接冲回整单。请核对实际红票明细、原蓝票行及退货数量。")
                    # This exact-row whole-original route is used for linked personal
                    # advances. It is a mirror, not a later-period goods-return entry.
                    # Do not start CancelOrder and only discover the AS-15 mismatch
                    # after writing. The actual red date remains untouched.
                    raise _bad(f"实际红票日 {day} 与原采购业务日 {order_day} 不同；个人垫付整单镜像须原券日一致。"
                               "异日实际退货及垫付责任须按独立正式更正核对；当前不自动关原垫付，本次未入账。")
                active=(active_receipts_for_sale(db,account,order.id) if old.related_order_type=="sale_order" else
                        active_payments_for_purchase(db,account,order.id))
                if active:raise _bad("原订单有实际有效收付款，红票不能证明资金已退；先按真实资金原次核对并正式处理，不自动把原期银行流水冲掉")
                children.append(("CancelOrder",RowRef(order.__tablename__,order.id)))
            else:raise _bad("无原行红票不是明确首次全额错误更正，或原采购已有正式补票/退货；不能猜原商品/剩余数量或重复冲回")
    elif old.related_order_type=="expense":
        if not single_full:raise _bad("部分费用红票需确切原费用和金额更正事实，不能整单冲回")
        if not order.is_reversed:children.append(("ReverseExpense",RowRef(order.__tablename__,order.id)))
        else:
            moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.EXPENSE.value,source_id=order.id,
                state=AccountMoveState.POSTED,is_reversal=False).all()
            if len(moves)!=1 or db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=moves[0].id,is_reversal=True,state=AccountMoveState.POSTED).count()!=1:
                raise _bad("原费用已冲红状态与真实原凭证链接未核")
    elif old.related_order_type=="fixed_asset":
        if not single_full:raise _bad("部分固定资产红票须正式资产原值更正，不能整卡冲回")
        if order.status!="已冲红":children.append(("ReverseFixedAssetPurchase",RowRef(order.__tablename__,order.id)))
        else:
            moves=db.query(AccountMove).filter(AccountMove.ledger_id==scope.gl_ledger_id,AccountMove.source_type.in_((EntityType.FIXED_ASSET.value,EntityType.FIXED_ASSET_PURCHASE.value)),
                AccountMove.source_id==order.id,AccountMove.state=="posted",AccountMove.is_reversal==False).all()
            if len(moves)!=1 or db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=moves[0].id,is_reversal=True,state=AccountMoveState.POSTED).count()!=1:
                raise _bad("已冲红资产状态与真实原购入凭证链接未核")
    else:raise _bad("关联业务来源尚无正式反向合同")
    # Automatic cash handling is never inferred from a red tax document.
    if cmd.cash_handling not in (None,"","reject"):raise _bad("红票写入不推断退款；实际资金反向须用其独立已核原单和日期合同")
    return old,red,order,day,full,tuple(children)


def validate_reverse_invoice_preview(cmd,db):
    """Use the same real reversal facts without acquiring a write lock or posting."""
    if _old(cmd,db) is not None:
        return
    _facts(db,cmd.account_id,cmd,preview=True)


def validate_reverse_invoice(cmd,db):
    old,red,order,day,full,children=_facts(db,cmd.account_id,cmd,preconfirmation=True)
    cmd.approval_summary=(f"实际红票 {red.invoice_no} #{red.id} 冲减原蓝票 {old.invoice_no} #{old.id}，记账日 {day}，"
                         f"价税金额 {red.amount_with_tax_l1}；原业务 {old.related_order_type or '历史独立票'} #{old.related_order_id or ''}；"
                         +("完整覆盖原票" if full else "仅明确部分")+f"；不推断现金退款；原因 {cmd.reason}")


def _plan(cmd,db,scope):
    if _old(cmd,db):
        orig,red=_actual(db,scope.account_id,cmd.original_invoice_id,cmd.red_invoice_id)
        refs=(("original",RowRef("invoices",orig.id)),("red",RowRef("invoices",red.id)))
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),frozenset({"original","red"}),
            proven_replay_refs=refs,no_financial_effect_reason="同确切已正式入账原红票原次，返回原事实；不重复红冲")
    orig,red,order,day,full,child_sources=_facts(db,scope.account_id,cmd)
    oref=RowRef("invoices",orig.id);rref=RowRef("invoices",red.id)
    refs=frozenset({oref,rref})
    permits=(
        WritePermit("red_booking","invoices",Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({rref}),
          relation_refs=frozenset({oref}),fields=frozenset({"booked_date_l1"}),min_count=1,max_count=1),
        WritePermit("blue_state","invoices",Operation.UPDATE,WriteRole.SETTLEMENT,row_refs=frozenset({oref}),
          relation_refs=frozenset({rref}),fields=frozenset({"is_reversed","reversed_at"}),min_count=1 if full else 0,max_count=1),
        WritePermit("red_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=refs,
          expected_attrs=(("entity_type",EntityType.INVOICE.value),("operation","reverse")),min_count=1,max_count=1),
        WritePermit("red_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({rref}),max_count=2),
        WritePermit("blue_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({oref}),max_count=2))
    children=frozenset(name for name,_ in child_sources)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),permits,frozenset({"original","red"}),
        children=children,required_children=children,required_child_counts=tuple((n,1) for n in sorted(children)),
        required_child_sources=child_sources,source_refs=refs)


def _read(cmd,db,result,scope):
    orig,red=_actual(db,scope.account_id,cmd.original_invoice_id,cmd.red_invoice_id)
    return (ResultProof("original",RowRef("invoices",orig.id),scope,True,
        result["original_invoice"].id==orig.id and orig.is_reversed==red_covers_original(db,orig)),
        ResultProof("red",RowRef("invoices",red.id),scope,True,result["red_invoice"].id==red.id and red.booked_date_l1==_day(red.issue_date_l1)))


def _prior(cmd,db,scope):return _old(cmd,db) is not None


def _observe_parent(db,records,scope):
    if not records:return (),()
    booked=[db.get(models.Invoice,r["row_id"]) for r in records if r["table"]=="invoices" and "booked_date_l1" in r["changed_fields"]]
    if len(booked)!=1 or booked[0] is None:return (),(ImpactViolation("UNOBSERVED_WRITE","invoices"),)
    red=booked[0];orig=db.get(models.Invoice,red.related_original_invoice_id)
    if (not red.is_red_invoice or orig is None or orig.account_id!=scope.account_id or red.account_id!=scope.account_id
            or red.booked_date_l1!=_day(red.issue_date_l1)):
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY","invoices"),)
    oref=RowRef("invoices",orig.id);rref=RowRef("invoices",red.id);refs=frozenset({oref,rref})
    writes,errors=[],[]
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"];row=RowRef(t,i);facts=r["after"];dates=frozenset({red.booked_date_l1});attrs=()
        if facts.get("account_id")!=scope.account_id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        if t=="invoices" and op=="update" and i in (orig.id,red.id):
            role=WriteRole.FACT if i==red.id else WriteRole.SETTLEMENT
        elif t in ("operation_logs","audit_logs") and op=="insert" and facts.get("entity_id") in (orig.id,red.id):
            role=WriteRole.AUDIT;dates=frozenset()
            if t=="operation_logs":
                log=db.get(models.OperationLog,i)
                if log is None or log.operation!="reverse" or log.entity_type!=EntityType.INVOICE.value or log.entity_id!=orig.id or (
                        log.business_source or {}).get("red_invoice_id")!=red.id:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                attrs=(("entity_type",EntityType.INVOICE.value),("operation","reverse"))
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        related=refs if t!="audit_logs" else frozenset({RowRef("invoices",facts["entity_id"])})
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],related,attributes=attrs))
    return tuple(writes),tuple(errors)


REVERSE_INVOICE_IMPACT=ImpactDecl(_plan,_read,_observe_parent,_prior)


def _line_facts(db,scope,cmd):
    from services.return_allocation import prepare_return
    old,red=_actual(db,scope.account_id,cmd.original_invoice_id,cmd.red_invoice_id)
    if not red.booked_date_l1 or not red.items or old.related_order_type not in (EntityType.SALE_ORDER.value,EntityType.PURCHASE_ORDER.value):
        raise _bad("必须真实原按行红票及其实际记账日")
    order=resolve_invoice_source_link(db,scope.account_id,old.related_order_type,old.related_order_id)
    if order.status!=OrderStatus.COMPLETED:raise _bad("原订单未完成或已经整单作废")
    sale=old.related_order_type=="sale_order"
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=old.related_order_type,
        source_id=order.id,state=AccountMoveState.POSTED,is_reversal=False).all()
    if len(moves)!=1 or db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=moves[0].id,is_reversal=True,state=AccountMoveState.POSTED).first():
        raise _bad("实际原订单有效凭证未唯一核实")
    if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.INVOICE.value,source_id=red.id,state=AccountMoveState.POSTED).first():
        raise _bad("该红票已有原实际财务凭证，禁止重复")
    account=db.get(models.Account,scope.account_id)
    day=red.booked_date_l1
    from services.taxpayer_history import resolve_identity_record
    taxpayer=resolve_identity_record(db,account,day)["taxpayer_type_l3"]
    effective=None
    if not sale:
        from services.purchase_effective_basis import effective_purchase_basis
        effective=effective_purchase_basis(db,scope.account_id,order,as_of=day)
        liability,partner,partner_type,debits=effective["liability"],effective["partner"],effective["partner_type"],effective["debits"]
        if effective["vat"] and (effective["tax_invoice"] is None or effective["tax_invoice"].id!=old.id):
            raise _bad("实际进项税额来源不是本次原蓝票，红票税额与原认证来源需先核对")
    enable_vat=bool(effective and effective["vat"])
    if sale:
        from account_codes import ACCOUNTS_RECEIVABLE
        liability,partner,partner_type,debits=ACCOUNTS_RECEIVABLE,order.customer_id or 0,EntityType.CUSTOMER.value,{}
    input_rows={i.product_id:i for i in order.items};original_rows={i.id:i for i in old.items}
    if len(input_rows)!=len(order.items):raise _bad("原订单商品关系非唯一")
    allocation_rows=[];qty_products=set();cost_total=Decimal(0);cost_groups={};tax_total=Decimal(0);gross_total=Decimal(0);net_total=Decimal(0)
    for item in red.items:
        line=original_rows.get(item.original_invoice_item_id);ordered=input_rows.get(item.product_id)
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=item.product_id).one_or_none()
        if line is None or ordered is None or product is None or line.product_id!=item.product_id:
            raise _bad("实际红票每一行必须同蓝票原行及原订单商品对应")
        if any(v is None for v in (item.quantity_l1,item.tax_amount_l1,item.amount_with_tax_l1,item.total_price_l1)):
            raise _bad("实际红票行金额或数量缺失")
        qty=abs(item.quantity_l1);tax=abs(item.tax_amount_l1);gross=abs(item.amount_with_tax_l1);net=abs(item.total_price_l1)
        net_total+=net
        if red.change_type_l1=="allowance":
            if qty:raise _bad("折让不退实际数量，红字折让行数量必须为0")
            if not sale and (net or (tax and not enable_vat)):raise _bad("原采购折让只允许实际已抵扣税额明确的现有口径")
            gross_total+=gross;tax_total+=tax if sale or enable_vat else Decimal(0)
            continue
        if qty<=0 or item.product_id in qty_products:raise _bad("红票实际退货数量必须正数且原商品关系不重复")
        qty_products.add(item.product_id)
        stock_rows=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=old.related_order_type,
            source_id=order.id,product_id=product.id).all()
        if product.track_inventory_l3 and (len(stock_rows)!=1 or stock_rows[0].total_cost_l2 is None):
            raise _bad("实际原商品库存成本流水缺失或非唯一，不按现时均价猜")
        if stock_rows and (len(stock_rows)!=1 or abs(stock_rows[0].quantity_l1)!=ordered.quantity_l1):
            raise _bad("原订单库存数量与实际明细不同")
        if sale:
            original_cost=sale_original_cost(db,scope.account_id,order,ordered)
            original_tax=Decimal(0)
        else:
            actual_line=effective["lines"][product.id]
            original_cost=actual_line["cost"];original_tax=actual_line["tax"]
        alloc=prepare_return(db,account_id=scope.account_id,order_type=old.related_order_type,order_id=order.id,
            product_id=product.id,return_type=EntityType.INVOICE.value,return_date=day,quantity=qty,original_quantity=ordered.quantity_l1,
            original_cost=original_cost,original_tax=original_tax)
        allocation_rows.append((product,ordered,stock_rows[0] if stock_rows else None,alloc))
        cost_total+=alloc.current_cost
        if not sale:
            if alloc.current_cost+(tax if enable_vat else Decimal(0))!=gross:
                raise _bad("红票票面金额与原有效成本及实际税额分摊不完全一致，不吞尾差")
            from account_codes import ADMINISTRATIVE_EXPENSES
            code=order.inventory_account_code_l3 if product.track_inventory_l3 else ADMINISTRATIVE_EXPENSES
            if alloc.current_cost and code not in debits:raise _bad("原采购红票成本科目与真实原凭证不一致")
            cost_groups[code]=cost_groups.get(code,Decimal(0))+alloc.current_cost
        tax_total+=tax if sale or enable_vat else Decimal(0)
        gross_total+=gross
    if gross_total<=0:raise _bad("红票实际可冲金额非正，没有合法财务调整")
    from services.personal_advance_link import require_purchase_advance_source
    advance=require_purchase_advance_source(db,scope.account_id,order) if not sale else None
    if advance is not None:
        raise _bad("按行红票不能关闭整笔原个人垫付；须真实整单原凭证冲回或明确责任更正")
    advance=None
    return old,red,order,sale,day,liability,partner,partner_type,taxpayer,cost_total,cost_groups,tax_total,net_total,gross_total,allocation_rows,advance,enable_vat


def validate_red_adjustment(cmd,db):
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    from commands.impact_runtime import actual_auth_scope
    frame=db.info.get(IMPACT_FRAME_KEY);parent=frame.parent if frame else None
    if not parent or parent.plan.command_name!="ReverseInvoice" or (parent.cmd.original_invoice_id,parent.cmd.red_invoice_id)!=(cmd.original_invoice_id,cmd.red_invoice_id):
        raise _bad("正式按行红票过账只能由实际原红票反向父调用")
    _line_facts(db,actual_auth_scope(db,cmd.account_id,write=False),cmd)


def _line_plan(cmd,db,scope):
    from services.journal_layout import JournalLayoutBuilder
    from ._return_impact import _settlements
    from ._impact import _exact_order_journal_permits
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    old,red,order,sale,day,liability,partner,partner_type,taxpayer,cost,cost_groups,tax,net,gross,allocs,advance,enable_vat=_line_facts(db,scope,cmd)
    oref=RowRef(order.__tablename__,order.id);bref=RowRef("invoices",old.id);rref=RowRef("invoices",red.id);refs=frozenset({oref,bref,rref})
    kind=EntityType.SALE_RETURN if sale else EntityType.PURCHASE_RETURN
    permits=[WritePermit("original_settlement","sale_orders" if sale else "purchase_orders",Operation.UPDATE,WriteRole.SETTLEMENT,
        row_refs=frozenset({oref}),fields=frozenset({"payment_status"}),max_count=1),
        WritePermit("original_order_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({oref}),max_count=1),
        WritePermit("red_child_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=refs,relation_slots=("voucher",),
          expected_attrs=(("entity_type",EntityType.INVOICE.value),("operation","post_red_adjustment")),min_count=1,max_count=1)]
    for product,_,stock,allocation in allocs:
        related=refs|frozenset({RowRef("products",product.id)})
        permits.append(WritePermit(f"allocation_{product.id}","return_allocations",Operation.INSERT,WriteRole.FACT,relation_refs=related,
          expected_attrs=(("quantity",allocation.quantity),("current_cost",allocation.current_cost),("current_tax",allocation.current_tax),
                          ("return_type",EntityType.INVOICE.value),("order_type",old.related_order_type)),
          min_count=1,max_count=1))
        if stock is None:continue
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=product.id).one_or_none()
        if inv is None:raise _bad("红票实际原库存商品缓存缺失")
        permits.extend((
            WritePermit(f"red_stock_{product.id}","stock_moves",Operation.INSERT,WriteRole.FACT,relation_refs=related,
                 expected_attrs=(("source_type",old.related_order_type+"_reversal"),("quantity_l1",allocation.quantity if sale else -allocation.quantity),
                                 ("total_cost_l2",allocation.current_cost),("cause_source_type",EntityType.INVOICE.value)),min_count=1,max_count=1),
            WritePermit(f"red_cache_{product.id}","inventory",Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({RowRef("inventory",inv.id)}),
                relation_refs=related,fields=frozenset({"quantity_l4","total_value_l4","average_cost_l4","last_updated"}),min_count=1,max_count=1)))
    if sale:
        payload={"partner_id":partner,"total_with_tax":gross,"total_without_tax":net,"tax_amount":tax,"cost_return":cost,"taxpayer_type":taxpayer}
        permits.extend(journal_layout_permits(db,scope,day,financial_type=kind,source_type=EntityType.INVOICE.value,source_slot="red",source_payload=payload))
    else:
        journal=JournalLayoutBuilder(db)
        lines,journal_code,_=journal.build_purchase_return_from_allocations(liability,partner,partner_type,
            gross,cost_groups,enable_vat,tax)
        permits.extend(_exact_order_journal_permits(db,scope,day,kind,journal_code,lines,
            source_type=EntityType.INVOICE.value,source_slot="red"))
    if partner:
        aid=JournalLayoutBuilder(db).account_id(scope.gl_ledger_id,liability)
        permits.extend(_settlements(db,scope,aid,order,sale,partner,partner_type))
    children=frozenset({"CloseLinkedAdvance"}) if advance else frozenset()
    dates={day}
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset(dates),tuple(permits),
        frozenset({"original","red","order","voucher"}),children=children,required_children=children,
        required_child_counts=(("CloseLinkedAdvance",1),) if advance else (),
        required_child_sources=(("CloseLinkedAdvance",RowRef("personal_advances",advance.id)),) if advance else (),source_refs=refs)


def _line_read(cmd,db,result,scope):
    old,red=_actual(db,scope.account_id,cmd.original_invoice_id,cmd.red_invoice_id)
    order=resolve_invoice_source_link(db,scope.account_id,old.related_order_type,old.related_order_id)
    rows=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.INVOICE.value,source_id=red.id,
        state=AccountMoveState.POSTED,is_reversal=False,move_type=EntityType.SALE_RETURN.value if old.related_order_type=="sale_order" else EntityType.PURCHASE_RETURN.value).all()
    if len(rows)!=1:raise _bad("实际按行红票反向凭证非唯一")
    return (ResultProof("original",RowRef("invoices",old.id),scope,True,True),
        ResultProof("red",RowRef("invoices",red.id),scope,True,red.booked_date_l1==_day(red.issue_date_l1)),
        ResultProof("order",RowRef(order.__tablename__,order.id),scope,True,True),
        ResultProof("voucher",RowRef("account_moves",rows[0].id),scope,True,rows[0].id==result["move_id"] and rows[0].date_l1==red.booked_date_l1))


def _observe_lines(db,records,scope):
    from ._impact import _observed_settlement
    own={"stock_moves","inventory","return_allocations","sale_orders","purchase_orders","operation_logs","audit_logs"}
    journal=tuple(r for r in records if r["table"] not in own and r["table"]!="account_partial_reconciles" and
                 not(r["table"]=="account_move_lines" and r["operation"]=="update"))
    moves=[db.get(AccountMove,r["row_id"]) for r in journal if r["table"]=="account_moves" and r["operation"]=="insert"]
    if len(moves)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE","account_moves"),)
    voucher=moves[0];red=db.get(models.Invoice,voucher.source_id)
    blue=db.get(models.Invoice,red.related_original_invoice_id) if red else None
    if red is None or blue is None or red.account_id!=scope.account_id or blue.account_id!=scope.account_id:
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY","invoices"),)
    order=resolve_invoice_source_link(db,scope.account_id,blue.related_order_type,blue.related_order_id)
    refs={RowRef("invoices",red.id),RowRef("invoices",blue.id),RowRef(order.__tablename__,order.id)}
    writes,errors=observe_journal_posting(db,journal,scope,source_models={"invoice":(models.Invoice,"invoices")},audit_targets={})
    writes,errors=list(writes),list(errors)
    more,failures=_observed_settlement(db,records,scope,voucher);writes.extend(more);errors.extend(failures)
    valid_products={i.product_id for i in order.items}
    red_products={i.product_id for i in red.items}
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"]
        if t not in own:continue
        row=RowRef(t,i);facts=r["after"];role=WriteRole.FACT;dates=frozenset({red.booked_date_l1});related=set(refs);attrs=()
        if facts.get("account_id")!=scope.account_id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        if t in ("return_allocations","stock_moves","inventory"):
            pid=facts.get("product_id");product=db.get(models.Product,pid)
            if product is None or product.account_id!=scope.account_id or pid not in valid_products or pid not in red_products:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            related.add(RowRef("products",pid))
            if t=="return_allocations":
                if facts.get("return_type")!="invoice" or facts.get("return_id")!=red.id or facts.get("order_id")!=order.id or facts.get("order_type")!=blue.related_order_type:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                attrs=tuple((k,facts.get(k)) for k in ("quantity","current_cost","current_tax","return_type","order_type"))
                dates=frozenset({_day(facts["return_date"])})
            elif t=="stock_moves":
                if (facts.get("source_type")!=blue.related_order_type+"_reversal" or facts.get("source_id")!=red.id or
                        facts.get("ref_source_id")!=order.id or facts.get("cause_source_type")!=EntityType.INVOICE.value or facts.get("cause_source_id")!=red.id):
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                attrs=tuple((k,facts.get(k)) for k in ("source_type","quantity_l1","total_cost_l2","cause_source_type"))
                dates=frozenset({_day(facts["move_date_l1"])})
            else:
                if not db.query(models.StockMove.id).filter_by(account_id=scope.account_id,source_type=blue.related_order_type+"_reversal",
                        source_id=red.id,ref_source_id=order.id,product_id=pid).first():
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                role=WriteRole.DERIVED
        elif t==order.__tablename__ and i==order.id:role=WriteRole.SETTLEMENT
        elif t=="audit_logs" and facts.get("entity_type")==order.__tablename__ and facts.get("entity_id")==order.id:
            role=WriteRole.AUDIT;dates=frozenset()
        elif t=="operation_logs" and facts.get("entity_type")==EntityType.INVOICE.value and facts.get("entity_id")==red.id and facts.get("operation")=="post_red_adjustment":
            log=db.get(models.OperationLog,i)
            if (log.business_source or {}).get("voucher_id")!=voucher.id or (log.business_source or {}).get("original_invoice_id")!=blue.id:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            related.add(RowRef("account_moves",voucher.id));role=WriteRole.AUDIT;dates=frozenset()
            attrs=(("entity_type",EntityType.INVOICE.value),("operation","post_red_adjustment"))
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


POST_RED_ADJUSTMENT_IMPACT=ImpactDecl(_line_plan,_line_read,_observe_lines)
