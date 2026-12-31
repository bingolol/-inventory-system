"""Physical order lifecycle authority for cancellation and editable draft operations."""
from collections import Counter
from dataclasses import replace
from commands.impact_bank import _day,_bank_journal_permits,observe_bank_posting
from commands.impact_contract import (
    ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from enums import OrderStatus,OrderCancelCashHandling
from errors import BusinessError,ErrorCode
from operation_result import EntityType


def _load(cmd,db,scope):
    from ._order import _load_order
    order,_=_load_order(db,scope.account_id,cmd.order_type,cmd.order_id)
    sale=cmd.order_type=="sale"
    return sale,order,EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value


def _day_order(order,sale):
    return _day(order.sale_date_l1 if sale else order.purchase_date_l1)


def validate_cancel(cmd,db):
    from ._order import _load_order
    from services.order_cancel_guard import ensure_order_cancel_allowed
    order,_=_load_order(db,cmd.account_id,cmd.order_type,cmd.order_id)
    if order.status not in (OrderStatus.COMPLETED,OrderStatus.PENDING,OrderStatus.SUSPENDED):
        raise BusinessError(ErrorCode.ORDER_INVALID_STATE,data={"status":order.status,"action":"取消"})
    if cmd.reversal_date is not None or cmd.red_invoice_id is not None:
        import models
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame and frame.plan.command_name=="CancelOrder":frame=frame.parent
        if not frame or frame.plan.command_name!="ReverseInvoice" or frame.cmd.red_invoice_id!=cmd.red_invoice_id:
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"仅真实红票反向父可确定原单新冲红日"})
        red=db.query(models.Invoice).filter_by(id=cmd.red_invoice_id,account_id=cmd.account_id,is_red_invoice=True).one_or_none()
        original=db.query(models.Invoice).filter_by(id=frame.cmd.original_invoice_id,account_id=cmd.account_id,
            related_order_id=order.id,related_order_type=EntityType.SALE_ORDER.value if cmd.order_type=="sale" else EntityType.PURCHASE_ORDER.value).one_or_none()
        if not red or not original or red.related_original_invoice_id!=original.id or red.booked_date_l1 is None or _day(cmd.reversal_date)!=_day(red.booked_date_l1):
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"真实红票、原蓝票、原订单及记账日未唯一对应"})
    ensure_order_cancel_allowed(db,cmd.account_id,order,cmd.order_type,cmd.cash_handling)
    cmd.approval_summary=(f"取消{'销售' if cmd.order_type=='sale' else '采购'}原单 {order.order_no} #{order.id}，"
                          f"原业务日期 {_day_order(order,cmd.order_type=='sale')}，"
                          f"原含税金额 {order.total_price_l1}；"
                          +("已明确实际退款，逐笔冲销原收付款" if cmd.cash_handling==OrderCancelCashHandling.REFUND
                            else "若存在有效收付款则拒绝，绝不自动推断退款"))


def _no_audit(cmd,db,result):
    # Existing domain event is the one actual operation log; registered callback
    # deliberately does not write a second success log.
    return ()


def _cancel_plan(cmd,db,scope):
    import models
    from models_finance import AccountMove
    from services.order_cancel_guard import active_receipts_for_sale,active_payments_for_purchase
    from services.personal_advance_link import get_linked_purchase_advance,ensure_purchase_advance_can_reverse
    from services.voucher_derivation import effective_originals
    from commands.impact_cash_reverse import reversal_settlement_permits

    validate_cancel(cmd,db)
    sale,order,kind=_load(cmd,db,scope)
    ref=RowRef(order.__tablename__,order.id)
    posted=order.status==OrderStatus.COMPLETED
    role=WriteRole.FACT if posted else WriteRole.EVIDENCE
    permits=[WritePermit("cancel_state",order.__tablename__,Operation.UPDATE,role,row_refs=frozenset({ref}),
                         fields=frozenset({"status","payment_status"}),min_count=1,max_count=2),
        WritePermit("cancel_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
                    expected_attrs=(("entity_type",kind),("operation","update")),min_count=1,max_count=1),
        WritePermit("cancel_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
                    expected_attrs=(("entity_type",order.__tablename__),),max_count=2)]
    if not posted:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),frozenset({"order"}),
                          no_financial_effect_reason="原待处理/未来挂起订单未发生财务入账，只保留作废状态",
                          source_refs=frozenset({ref}))
    original_day=_day_order(order,sale);day=_day(cmd.reversal_date) if cmd.reversal_date else original_day
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    originals=effective_originals(db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id,source_type=kind,source_id=order.id,state="posted").all())
    if len(originals)!=1 or originals[0].date_l1!=original_day:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_voucher","field_label":"实际原订单唯一生效凭证及期间"})
    move=originals[0]
    for item in order.items:
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=item.product_id).one_or_none()
        historic=db.query(models.StockMove).filter_by(account_id=scope.account_id,product_id=item.product_id,
                                                       source_type=kind,source_id=order.id).all()
        if product is None or (not historic and product.track_inventory_l3):
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_stock_move","field_label":"原订单实际库存来源"})
        if not historic:continue
        if len(historic)!=1 or _day(historic[0].move_date_l1)!=original_day or abs(historic[0].quantity_l1)!=item.quantity_l1:
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原单库存流水存在数量/日期/原次歧义"})
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=product.id).one_or_none()
        if inv is None:raise BusinessError(ErrorCode.INVENTORY_CACHE_ROW_MISSING,data={"product_id":product.id})
        product_ref=RowRef("products",product.id)
        permits.extend((
            WritePermit(f"stock_{product.id}","stock_moves",Operation.INSERT,WriteRole.FACT,
                relation_refs=frozenset({ref,product_ref}),expected_attrs=(("source_type",kind+"_reversal"),
                ("quantity_l1",-historic[0].quantity_l1)),min_count=1,max_count=1),
            WritePermit(f"inventory_{product.id}","inventory",Operation.UPDATE,WriteRole.DERIVED,
                row_refs=frozenset({RowRef("inventory",inv.id)}),relation_refs=frozenset({ref,product_ref}),
                fields=frozenset({"quantity_l4","total_value_l4","average_cost_l4","last_updated"}),min_count=1,max_count=1),
        ))
    cash=(active_receipts_for_sale(db,scope.account_id,order.id) if sale else
          active_payments_for_purchase(db,scope.account_id,order.id))
    sources=tuple(("ReverseReceipt" if sale else "ReversePayment",RowRef("receipts" if sale else "payments",c.id)) for c in cash)
    dates={day}
    for c in cash: dates.add(_day(c.receipt_date_l1 if sale else c.payment_date_l1))
    if not sale:
        from services.purchase_effective_basis import _active_supplement
        if _active_supplement(db,scope.account_id,scope.gl_ledger_id,order,None):
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"原采购另有实际已生效认证补票价值/税额凭证；不能只取消原凭证留下补票，请按实际红票原行和有效成本链完整处理"})
        ensure_purchase_advance_can_reverse(db,scope.account_id,order)
        advance=get_linked_purchase_advance(db,scope.account_id,order.id)
        if advance and not advance.is_reversed:
            sources+=(("CloseLinkedAdvance",RowRef("personal_advances",advance.id)),)
            dates.add(day if cmd.reversal_date is not None else _day(advance.advance_date_l1))
    children=frozenset(name for name,_ in sources)
    permits.extend(_bank_journal_permits(db,scope,day,original=move,source_type=kind,source_slot="order"))
    # Cash children may first physically release original reconciliations. Only
    # those exact prior partial rows are optional in the enclosing order frame.
    from models_finance import AccountPartialReconcile,AccountMoveLine
    cash_ids={m.id for m in db.query(AccountMove).filter(
        AccountMove.ledger_id==scope.gl_ledger_id,AccountMove.source_type==(EntityType.RECEIPT.value if sale else EntityType.PAYMENT.value),
        AccountMove.source_id.in_([c.id for c in cash]),AccountMove.is_reversal==False,AccountMove.state=="posted")}
    for p in reversal_settlement_permits(db,scope,move):
        if p.table=="account_partial_reconciles" and p.operation is Operation.DELETE and p.row_refs:
            part=db.get(AccountPartialReconcile,next(iter(p.row_refs)).id)
            lines=[db.get(AccountMoveLine,i) for i in (part.debit_move_id,part.credit_move_id)] if part else []
            if any(line and line.move_id in cash_ids for line in lines):
                p=replace(p,min_count=0)
        permits.append(p)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset(dates),tuple(permits),
        frozenset({"order","voucher"}),children=children,required_children=children,
        required_child_counts=tuple(sorted(Counter(name for name,_ in sources).items())),
        source_refs=frozenset({ref}),required_child_sources=sources)


def _read_cancel(cmd,db,result,scope):
    from models_finance import AccountMove
    sale,order,kind=_load(cmd,db,scope)
    exact=order.status==OrderStatus.CANCELLED and result.id==order.id
    proof=[ResultProof("order",RowRef(order.__tablename__,order.id),scope,exact)]
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=kind,source_id=order.id,
                                         is_reversal=True,state="posted").all()
    if moves:
        if len(moves)!=1:
            raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"取消实际冲红凭证非唯一"})
        move=moves[0];proof.append(ResultProof("voucher",RowRef("account_moves",move.id),scope,
                             move.date_l1==(_day(cmd.reversal_date) if cmd.reversal_date else _day_order(order,sale)) and move.reversed_entry_id is not None))
    return tuple(proof)


def _observe_reversal_settlements(db,records,scope,original_move,voucher):
    from models_finance import AccountMove,AccountMoveLine,LedgerAccount
    writes,errors,affected=[],[],set()
    for rec in records:
        if rec.get("table")!="account_partial_reconciles":continue
        identity,op=rec["row_id"],rec["operation"]
        facts=rec["after"] if op=="insert" else rec["before"]
        if op not in ("insert","delete") or facts.get("ledger_id")!=scope.gl_ledger_id:
            errors.append(ImpactViolation("UNOBSERVED_WRITE","account_partial_reconciles"));continue
        lines=[db.get(AccountMoveLine,facts.get(k)) for k in ("debit_move_id","credit_move_id")]
        pivot=voucher.id if op=="insert" else original_move.id
        if not all(lines) or sum(line.move_id==pivot for line in lines)!=1:
            errors.append(ImpactViolation("UNOBSERVED_WRITE","account_partial_reconciles"));continue
        if any(db.get(AccountMove,line.move_id).ledger_id!=scope.gl_ledger_id
               or db.get(LedgerAccount,line.ledger_account_id).ledger_id!=scope.gl_ledger_id for line in lines):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY","account_partial_reconciles"));continue
        affected.update(line.id for line in lines)
        counterpart=next(line for line in lines if line.move_id!=pivot)
        writes.append(ObservedWrite("account_partial_reconciles",RowRef("account_partial_reconciles",identity),
            Operation(op),WriteRole.SETTLEMENT,scope,frozenset({voucher.date_l1}),rec["changed_fields"],
            frozenset({RowRef("account_moves",voucher.id),RowRef("account_move_lines",counterpart.id)})))
    for rec in records:
        if rec.get("table")!="account_move_lines" or rec.get("operation")!="update":continue
        identity=rec["row_id"];line=db.get(AccountMoveLine,identity)
        if line is None or identity not in affected:
            errors.append(ImpactViolation("UNOBSERVED_WRITE","account_move_lines"));continue
        writes.append(ObservedWrite("account_move_lines",RowRef("account_move_lines",identity),Operation.UPDATE,
            WriteRole.SETTLEMENT,scope,frozenset({voucher.date_l1}),rec["changed_fields"],
            frozenset({RowRef("account_moves",voucher.id),RowRef("ledger_accounts",line.ledger_account_id)}),
            attributes=(("is_new_voucher_line",line.move_id==voucher.id),)))
    return writes,errors


def _observe_cancel(db,records,scope):
    import models
    from models_finance import AccountMove
    roots=[r for r in records if r.get("table") in ("sale_orders","purchase_orders") and r.get("operation")=="update"]
    ids={(r["table"],r["row_id"]) for r in roots}
    if len(ids)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE",detail="取消原单未唯一核实"),)
    table,identity=next(iter(ids));sale=table=="sale_orders";model=models.SaleOrder if sale else models.PurchaseOrder
    kind=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value
    order=db.get(model,identity)
    if order is None or order.account_id!=scope.account_id:
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table),)
    ref=RowRef(table,identity);day=_day_order(order,sale)
    products={i.product_id for i in order.items}
    own={table,"inventory","stock_moves","audit_logs"}
    journal=tuple(r for r in records if r.get("table") not in own and r.get("table")!="account_partial_reconciles"
                  and not(r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,errors=observe_bank_posting(db,journal,scope,source_models={kind:(model,table)},audit_targets={kind:table})
    writes,errors=list(writes),list(errors)
    reversals=[db.get(AccountMove,r["row_id"]) for r in journal if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    posted=bool(reversals)
    if posted:
        if len(reversals)==1 and reversals[0] is not None:day=_day(reversals[0].date_l1)
        if len(reversals)!=1 or not reversals[0].is_reversal:
            errors.append(ImpactViolation("UNOBSERVED_WRITE","account_moves"))
        else:
            move=db.get(AccountMove,reversals[0].reversed_entry_id)
            if move is None or move.ledger_id!=scope.gl_ledger_id or move.source_id!=identity:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY","account_moves"))
            else:
                observed,failures=_observe_reversal_settlements(db,records,scope,move,reversals[0])
                writes.extend(observed);errors.extend(failures)
    elif any(r.get("table")=="account_partial_reconciles" or (r.get("table")=="account_move_lines" and r.get("operation")=="update") for r in records):
        errors.append(ImpactViolation("UNOBSERVED_WRITE","account_partial_reconciles"))
    for r in records:
        t,i,op=r.get("table"),r.get("row_id"),r.get("operation")
        if t not in own:continue
        row=RowRef(t,i);facts,before=r["after"],r.get("before",{})
        if facts.get("account_id")!=scope.account_id or (before and before.get("account_id")!=scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        role=WriteRole.FACT if posted else WriteRole.EVIDENCE
        dates=frozenset({day}) if posted else frozenset(); related={ref};attrs=()
        if t==table and i==identity:pass
        elif posted and t in ("stock_moves","inventory"):
            product=db.get(models.Product,facts.get("product_id"))
            if product is None or product.account_id!=scope.account_id or product.id not in products:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            related.add(RowRef("products",product.id))
            if t=="inventory":role=WriteRole.DERIVED
            elif facts.get("source_type")==kind+"_reversal" and facts.get("source_id")==order.id and facts.get("cause_source_id") is None:
                attrs=(("source_type",facts["source_type"]),("quantity_l1",facts.get("quantity_l1")))
                dates=frozenset({_day(facts["move_date_l1"])})
            else:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
        elif t=="audit_logs" and facts.get("entity_type")==table and facts.get("entity_id")==identity:
            role=WriteRole.AUDIT;dates=frozenset();attrs=(("entity_type",table),)
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


CANCEL_IMPACT=ImpactDecl(_cancel_plan,_read_cancel,_observe_cancel)


def _draft_parent(cmd, db, scope):
    from ._order import CancelOrder
    from ._lifecycle import require_order_draft, _assert_order_deletable
    from ._invoice_lines import reject_duplicate_products
    import models

    sale,order,kind=_load(cmd,db,scope)
    ref=RowRef(order.__tablename__,order.id)
    typ=type(cmd).__name__
    if typ=="RestoreOrder":
        return ImpactPlan(typ,scope,ImpactKind.READ_ONLY,frozenset(),(),
            no_financial_effect_reason="作废为终态；兼容入口只能拒绝恢复")
    replacing=typ=="UpdateOrderItems"
    deleting=typ=="DeleteOrder"
    cancellation=(not deleting) and ((replacing and not cmd.items) or
                  (not replacing and getattr(cmd,"status",None)==OrderStatus.CANCELLED and order.status!=OrderStatus.CANCELLED))
    if cancellation:
        cash=getattr(cmd,"cash_handling",None)
        child=_cancel_plan(CancelOrder(account_id=cmd.account_id,operator=cmd.operator,order_type=cmd.order_type,
                                       order_id=cmd.order_id,cash_handling=cash),db,scope)
        return ImpactPlan(typ,scope,child.kind,child.fact_dates,(),frozenset({"order"}),
            children=frozenset({"CancelOrder"}),required_children=frozenset({"CancelOrder"}),
            required_child_counts=(("CancelOrder",1),),required_child_sources=(("CancelOrder",ref),),
            source_refs=frozenset({ref}),no_financial_effect_reason=child.no_financial_effect_reason)
    if not deleting and not replacing and getattr(cmd,"status",None)==OrderStatus.COMPLETED and order.status==OrderStatus.PENDING:
        require_order_draft(db,order)
        edit=any(getattr(cmd,k,None) is not None for k in (
            "customer_id","supplier_id","payment_method","payment_status","inventory_account_code","notes","image_url"))
        names=frozenset({"ConfirmSuspendedOrder","UpdateOrderFields"} if edit else {"ConfirmSuspendedOrder"})
        return ImpactPlan(typ,scope,ImpactKind.POSTING,frozenset({_day_order(order,sale)}),(),frozenset({"order"}),
            children=names,required_children=names,required_child_counts=tuple((n,1) for n in sorted(names)),
            required_child_sources=tuple((n,ref) for n in sorted(names)),source_refs=frozenset({ref}))
    if deleting:_assert_order_deletable(db,order)
    else:require_order_draft(db,order)
    permits=[
        WritePermit("draft_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
            expected_attrs=(("entity_type",kind),("operation","delete" if deleting else "update")),min_count=1,max_count=1),
        WritePermit("draft_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
                    expected_attrs=(("entity_type",order.__tablename__),),max_count=3)]
    if deleting:
        permits.append(WritePermit("delete_draft",order.__tablename__,Operation.DELETE,WriteRole.EVIDENCE,
            row_refs=frozenset({ref}),min_count=1,max_count=1))
    else:
        fields={k for k in (("customer_id","payment_status","notes","image_url") if sale else
                 ("supplier_id","payment_status","payment_method","notes","image_url","inventory_account_code"))
                if getattr(cmd,k,None) is not None}
        if "inventory_account_code" in fields:
            fields.remove("inventory_account_code");fields.add("inventory_account_code_l3")
        if replacing: fields.update(("total_price_l1","tax_amount_l1"))
        if fields:
            partner_id=getattr(cmd,"customer_id" if sale else "supplier_id",None)
            related=set()
            if partner_id is not None:
                partner=db.query(models.Customer if sale else models.Supplier).filter_by(
                    account_id=scope.account_id,id=partner_id).one_or_none()
                if partner is None:raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"往来方不属于当前账套"})
                related.add(RowRef("customers" if sale else "suppliers",partner.id))
            permits.append(WritePermit("draft_fields",order.__tablename__,Operation.UPDATE,WriteRole.EVIDENCE,
                row_refs=frozenset({ref}),relation_refs=frozenset(related),fields=frozenset(fields),max_count=2))
    if deleting or replacing:
        for item in order.items:
            permits.append(WritePermit(f"old_item_{item.id}",item.__tablename__,Operation.DELETE,WriteRole.EVIDENCE,
                row_refs=frozenset({RowRef(item.__tablename__,item.id)}),relation_refs=frozenset({ref}),
                min_count=1,max_count=1))
    if replacing:
        reject_duplicate_products(cmd.items)
        for row in cmd.items:
            product=db.query(models.Product).filter_by(account_id=scope.account_id,id=row["product_id"]).one_or_none()
            if product is None:raise BusinessError(ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":row["product_id"]})
            permits.append(WritePermit(f"new_item_{product.id}","sale_items" if sale else "purchase_items",Operation.INSERT,
                WriteRole.EVIDENCE,relation_refs=frozenset({ref,RowRef("products",product.id)}),
                expected_attrs=(("quantity_l1",row["quantity"]),),min_count=1,max_count=1))
    return ImpactPlan(typ,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),frozenset({"order"}),
        absent_slots=frozenset({"order"}) if deleting else frozenset(),source_refs=frozenset({ref}),
        no_financial_effect_reason="实际无库存、凭证、税票或结算关联的可编辑草稿；只改明确原单字段或原草稿明细，不产生入账")


def _draft_read(cmd,db,result,scope):
    import models
    sale=cmd.order_type=="sale";model=models.SaleOrder if sale else models.PurchaseOrder
    actual=db.query(model).filter_by(account_id=scope.account_id,id=cmd.order_id).one_or_none()
    deleting=type(cmd).__name__=="DeleteOrder"
    exists=actual is not None
    exact=(not exists and result is True) if deleting else exists
    if exists and getattr(cmd,"status",None) in (OrderStatus.COMPLETED,OrderStatus.CANCELLED):
        exact=exact and actual.status==cmd.status
    if exists and type(cmd).__name__=="UpdateOrderItems":
        expected={i["product_id"]:i["quantity"] for i in cmd.items}
        exact=exact and (actual.status==OrderStatus.CANCELLED if not expected else
                {i.product_id:i.quantity_l1 for i in actual.items}==expected)
    if exists and type(cmd).__name__=="UpdateOrderFields":
        for requested,field in (("customer_id","customer_id"),("supplier_id","supplier_id"),
            ("payment_method","payment_method"),("payment_status","payment_status"),
            ("inventory_account_code","inventory_account_code_l3"),("notes","notes"),("image_url","image_url")):
            value=getattr(cmd,requested,None)
            if value is not None:exact=exact and getattr(actual,field,None)==value
    if type(cmd).__name__=="RestoreOrder":return ()
    return (ResultProof("order",RowRef(model.__tablename__,cmd.order_id),scope,exists,exact),)


def _observe_draft(db,records,scope):
    import models
    if not records:return (),()
    writes,errors=[],[]
    root_tables={"sale_orders":"sale_order","purchase_orders":"purchase_order"}
    roots={(r["table"],r["row_id"]) for r in records if r.get("table") in root_tables}
    if not roots:
        roots={(("sale_orders" if r["after"].get("entity_type")==EntityType.SALE_ORDER.value else "purchase_orders"),r["after"].get("entity_id"))
               for r in records if r.get("table")=="operation_logs" and r["after"].get("entity_type") in root_tables.values()}
    if len(roots)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE",detail="草稿原单实际身份不唯一"),)
    table,oid=next(iter(roots));sale=table=="sale_orders";ref=RowRef(table,oid)
    model=models.SaleOrder if sale else models.PurchaseOrder
    actual=db.get(model,oid)
    root_before=next((r["before"] for r in records if r.get("table")==table and r.get("operation")=="delete"),None)
    if (actual is None and (not root_before or root_before.get("account_id")!=scope.account_id)) or (
        actual is not None and actual.account_id!=scope.account_id):
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref),)
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"];facts=r["before"] if op=="delete" else r["after"]
        row=RowRef(t,i);refs={ref};role=WriteRole.EVIDENCE;attrs=()
        if op not in ("insert","update","delete"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
        if t==table and i==oid and facts.get("account_id")==scope.account_id:
            partner=facts.get("customer_id" if sale else "supplier_id")
            if partner:
                partner_row=db.get(models.Customer if sale else models.Supplier,partner)
                if partner_row is None or partner_row.account_id!=scope.account_id:
                    errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
                refs.add(RowRef("customers" if sale else "suppliers",partner))
        elif t==("sale_items" if sale else "purchase_items") and facts.get("order_id")==oid:
            product=db.get(models.Product,facts.get("product_id"))
            if product is None or product.account_id!=scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            refs.add(RowRef("products",product.id));attrs=(("quantity_l1",facts.get("quantity_l1")),)
        elif t in ("operation_logs","audit_logs") and op=="insert" and facts.get("account_id")==scope.account_id and facts.get("entity_id")==oid:
            role=WriteRole.AUDIT
            if t=="operation_logs" and facts.get("entity_type")==root_tables[table]:
                attrs=(("entity_type",root_tables[table]),("operation",facts.get("operation")))
            elif t=="audit_logs" and facts.get("entity_type")==table:attrs=(("entity_type",table),)
            else:errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,changed_fields=r["changed_fields"],related=frozenset(refs),attributes=attrs))
    return tuple(writes),tuple(errors)


DRAFT_IMPACT=ImpactDecl(_draft_parent,_draft_read,_observe_draft)


def validate_draft(cmd,db):
    from ._order import _load_order
    _load_order(db,cmd.account_id,cmd.order_type,cmd.order_id)
    # Real draft blockers/field policies depend on selected operation; the
    # resolver and existing domain handler enforce them under the same lock.


def validate_confirm(cmd,db):
    import models
    from ._order import _load_order
    from ._lifecycle import require_order_draft
    from policy.business_date import require_business_date_reached
    order,_=_load_order(db,cmd.account_id,cmd.order_type,cmd.order_id)
    sale=cmd.order_type=="sale"
    if cmd.expected_state not in (OrderStatus.PENDING,OrderStatus.SUSPENDED) or order.status!=cmd.expected_state:
        raise BusinessError(ErrorCode.ORDER_INVALID_STATE,data={"status":order.status,"action":"确认原单入账"})
    if cmd.expected_state==OrderStatus.PENDING:
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame is None or frame.parent is None or frame.parent.plan.command_name!="UpdateOrderFields":
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"待处理草稿须经真实原单状态转换确认"})
        require_order_draft(db,order)
    require_business_date_reached(_day_order(order,sale))
    if not order.items:raise BusinessError(ErrorCode.ORDER_EMPTY_ITEMS,data={"order_type":"销售单" if sale else "采购单"})
    if order.auto_generated_from:
        invoices=db.query(models.Invoice).filter_by(account_id=cmd.account_id,invoice_no=order.auto_generated_from,
            related_order_type=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value,related_order_id=order.id,
            is_reversed=False,is_red_invoice=False).all()
        if len(invoices)!=1:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_invoice","field_label":"同账原单唯一有效源发票"})
    elif order.source_type==EntityType.INVOICE.value:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_invoice","field_label":"已明示发票来源的原订单凭据"})


def _confirm_plan(cmd,db,scope):
    import models
    from account_codes import ACCOUNTS_PAYABLE,ACCOUNTS_RECEIVABLE,INVENTORY_GOODS,MAIN_BUSINESS_COST,MAIN_BUSINESS_INCOME,VAT_SMALL_SCALE,VAT_OUTPUT
    from engine_finance import FinanceEngine
    from engine_inventory import InventoryEngine
    from engine_journal import JournalEngine
    from enums import PaymentMethod
    from models_finance import AccountMove
    from commands.impact_bank import _journal_scope_permits
    from ._impact import _settlement_permits
    sale,order,kind=_load(cmd,db,scope);ref=RowRef(order.__tablename__,order.id);day=_day_order(order,sale)
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,source_type=kind,source_id=order.id).first():
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"待处理/挂起原单已存在财务凭证，不重复入账"})
    if db.query(models.StockMove.id).filter_by(account_id=scope.account_id,source_type=kind,source_id=order.id).first():
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"待处理/挂起原单已存在库存流水，不重复入账"})
    # Source date/status is checked again inside the actual child frame before DML.
    permits=[
        WritePermit("confirm_state",order.__tablename__,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({ref}),
            fields=frozenset({"status"}),min_count=1,max_count=1),
        WritePermit("confirm_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
            expected_attrs=(("entity_type",kind),("operation","update")),min_count=1,max_count=1),
        WritePermit("confirm_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
            expected_attrs=(("entity_type",order.__tablename__),),max_count=2)]
    positive_cost=False;stock_engine=InventoryEngine(db)
    for item in order.items:
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=item.product_id).one_or_none()
        if product is None:raise BusinessError(ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":item.product_id})
        pref=RowRef("products",product.id)
        if sale:
            permits.append(WritePermit(f"cost_snapshot_{item.id}",item.__tablename__,Operation.UPDATE,WriteRole.DERIVED,
                row_refs=frozenset({RowRef(item.__tablename__,item.id)}),relation_refs=frozenset({ref,pref}),
                fields=frozenset({"unit_cost_l2"}),max_count=1))
        if not product.track_inventory_l3:continue
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=product.id).one_or_none()
        if sale:
            _,_,_,cost,_,_,_=stock_engine.prepare_outbound_cost(scope.account_id,product,item.quantity_l1);positive_cost|=cost>0
        if inv is None:
            permits.append(WritePermit(f"new_inventory_{product.id}","inventory",Operation.INSERT,WriteRole.DERIVED,
                relation_refs=frozenset({ref,pref}),min_count=1,max_count=1))
        permits.extend((
            WritePermit(f"inventory_{product.id}","inventory",Operation.UPDATE,WriteRole.DERIVED,
                row_refs=frozenset({RowRef("inventory",inv.id)}) if inv else frozenset(),relation_refs=frozenset({ref,pref}),
                fields=frozenset({"quantity_l4","total_value_l4","average_cost_l4","last_updated"}),min_count=1,max_count=1),
            WritePermit(f"stock_{product.id}","stock_moves",Operation.INSERT,WriteRole.FACT,relation_refs=frozenset({ref,pref}),
                expected_attrs=(("source_type",kind),("quantity_l1",-item.quantity_l1 if sale else item.quantity_l1)),min_count=1,max_count=1),
        ))
    journal=JournalEngine(db);finance=FinanceEngine(db,scope.account_id);partner=order.customer_id if sale else order.supplier_id
    if sale:
        config=finance._account_config(day)
        tax=VAT_SMALL_SCALE if config["taxpayer_type"]=="small_scale" else VAT_OUTPUT
        codes=[ACCOUNTS_RECEIVABLE,MAIN_BUSINESS_INCOME,tax]
        if positive_cost:codes.extend((MAIN_BUSINESS_COST,INVENTORY_GOODS))
        ids=[journal._get_leaf_account_id(scope.gl_ledger_id,code) for code in codes]
        layout=tuple((identity,partner or 0,EntityType.CUSTOMER.value) if code==ACCOUNTS_RECEIVABLE else (identity,None,None)
                     for code,identity in zip(codes,ids))
        permits.extend(_journal_scope_permits(db,scope,day,EntityType.SALE_ORDER,"SALE",ids,
            source_type=kind,source_slot="order",line_layout=layout))
        permits.extend(_settlement_permits(db,scope,partner,sale,ids[0]))
    else:
        payload=finance.purchase_journal_source(order)
        permits.extend(_bank_journal_permits(db,scope,day,financial_type=EntityType.PURCHASE_ORDER,
            source_type=kind,source_slot="order",source_payload=payload))
        if order.payment_method!=PaymentMethod.PRIVATE_ADVANCE:
            ap=journal._get_leaf_account_id(scope.gl_ledger_id,ACCOUNTS_PAYABLE)
            permits.extend(_settlement_permits(db,scope,partner,sale,ap))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),
        frozenset({"order","voucher"}),source_refs=frozenset({ref}))


def _confirm_read(cmd,db,result,scope):
    from models_finance import AccountMove
    sale,order,kind=_load(cmd,db,scope)
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=kind,source_id=order.id,
                                         state="posted",is_reversal=False).all()
    if len(moves)!=1:
        raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"确认实际原单凭证未唯一核实"})
    return (ResultProof("order",RowRef(order.__tablename__,order.id),scope,True,
                        order.status==OrderStatus.COMPLETED and result.id==order.id),
            ResultProof("voucher",RowRef("account_moves",moves[0].id),scope,True,
                        moves[0].date_l1==_day_order(order,sale)))


def _observe_confirm(db,records,scope):
    from ._impact import _observe_order
    roots={r["table"] for r in records if r["table"] in ("sale_orders","purchase_orders")}
    if len(roots)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE",detail="到期确认实际原单未唯一核实"),)
    return _observe_order(db,records,scope,next(iter(roots))=="sale_orders")


CONFIRM_IMPACT=ImpactDecl(_confirm_plan,_confirm_read,_observe_confirm)
