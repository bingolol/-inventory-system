"""Actual manual return effects: original order, actual current return date and
precise new return root, per-product allocation/stock, source-bound journal.
"""
from enums import AccountMoveState, InvoiceDirection
from decimal import Decimal

from commands.impact_journal import journal_day as _day, journal_layout_permits, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole,
)
from commands.impact_runtime import verify_gl_ownership
from commands.orders._impact import _observed_settlement, _exact_order_journal_permits
from commands.orders._return_request import return_request_identity,validate_return_request,read_return_replay
from errors import BusinessError,ErrorCode
from operation_result import EntityType
from policy.business_date import as_business_date


def _source(db,cmd,scope):
    from models import SaleOrder,PurchaseOrder
    from models_finance import SaleReturn,PurchaseReturn
    sale=cmd.order_type=="sale"
    model,ret_model=(SaleOrder,SaleReturn) if sale else (PurchaseOrder,PurchaseReturn)
    order=db.query(model).filter_by(account_id=scope.account_id,id=cmd.order_id).one_or_none()
    if order is None:
        raise BusinessError(ErrorCode.ORDER_NOT_FOUND,data={"order_type":"销售单" if sale else "采购单","order_id":cmd.order_id})
    return sale,order,ret_model,EntityType.SALE_RETURN if sale else EntityType.PURCHASE_RETURN


def _prior(cmd,db,scope):
    return read_return_replay(cmd,db) is not None


def _document_no(db,scope,day,sale,refslot):
    from models import DocumentSequence
    prefix="XT" if sale else "CT"
    old=db.query(DocumentSequence).filter_by(account_id=scope.account_id,doc_type=prefix,period_key=day.isoformat()).one_or_none()
    return WritePermit("return_number","document_sequences",Operation.UPDATE if old else Operation.INSERT,WriteRole.DERIVED,
        row_refs=frozenset({RowRef("document_sequences",old.id)}) if old else frozenset(),relation_slots=(refslot,),
        fields=frozenset({"last_number","updated_at"}),expected_attrs=(("doc_type",prefix),("period_key",day.isoformat()),
            ("last_number",old.last_number+1 if old else 1)),min_count=1,max_count=1)


def _settlements(db,scope,account_id,order,sale,partner_id,partner_type):
    from engine_receivable import ReceivableEngine
    from models_finance import LedgerAccount
    partner=partner_id
    if not partner or not partner_type:return ()
    gl_account=db.get(LedgerAccount,account_id)
    engine=ReceivableEngine(db)
    rows=engine.candidate_lines_for_identity(ledger_id=scope.gl_ledger_id,partner_id=partner,
        partner_type=partner_type,account_type=gl_account.account_type,is_debit=not sale)
    keys=engine.linked_key_sets_for_moves({line.move_id for line,_ in rows})
    original_key={(EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value,order.id)}
    eligible=[line for line,_ in rows if engine._candidate_allowed(line,keys,original_key,True)]
    permissions=[]
    for line in eligible:
        ref=RowRef("account_move_lines",line.id)
        permissions.extend((
            WritePermit(f"return_settlement_{line.id}","account_move_lines",Operation.UPDATE,WriteRole.SETTLEMENT,
                        row_refs=frozenset({ref}),relation_slots=("voucher",),fields=frozenset({"reconciled","amount_residual_l2"}),max_count=1),
            WritePermit(f"return_allocation_{line.id}","account_partial_reconciles",Operation.INSERT,WriteRole.SETTLEMENT,
                        relation_refs=frozenset({ref}),relation_slots=("voucher",),max_count=1),
        ))
    if eligible:
        permissions.append(WritePermit("new_return_settlement","account_move_lines",Operation.UPDATE,WriteRole.SETTLEMENT,
            relation_refs=frozenset({RowRef("ledger_accounts",account_id)}),relation_slots=("voucher",),
            fields=frozenset({"reconciled","amount_residual_l2"}),expected_attrs=(("is_new_voucher_line",True),),
            max_count=len(eligible)))
    return tuple(permissions)


def _resolve(cmd,db,scope):
    import models
    from account_codes import ACCOUNTS_RECEIVABLE
    from services.journal_layout import JournalLayoutBuilder
    from services.return_allocation import prepare_return
    from services.purchase_return_source import group_purchase_return_costs
    from ._sale import prepare_sale_return
    from ._purchase import prepare_purchase_return

    sale,order,ret_model,kind=_source(db,cmd,scope)
    prior=read_return_replay(cmd,db)
    original=RowRef(order.__tablename__,order.id)
    day=as_business_date(cmd.return_date)
    slots=frozenset({"order","return","voucher"})
    if prior is not None:
        proof=_read(cmd,db,prior,scope)
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),(),slots,
                          proven_replay_refs=tuple((p.slot,p.ref) for p in proof),source_refs=frozenset({original}))
    validate_return_request(cmd,db)
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    key,fingerprint=return_request_identity(cmd)
    order_kind=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value
    permits=[
        WritePermit("return",ret_model.__tablename__,Operation.INSERT,WriteRole.FACT,result_slot="return",
            relation_refs=frozenset({original}),expected_attrs=(("idempotency_key",key),("request_fingerprint",fingerprint)),
            min_count=1,max_count=1),
        WritePermit("post_return",ret_model.__tablename__,Operation.UPDATE,WriteRole.FACT,row_slot="return",
            relation_slots=("voucher",),fields=frozenset({"status","move_id"}),min_count=1,max_count=1),
        _document_no(db,scope,day,sale,"return"),
        WritePermit("current_order_status",order.__tablename__,Operation.UPDATE,WriteRole.SETTLEMENT,
            row_refs=frozenset({original}),relation_slots=("return",),fields=frozenset({"payment_status"}),max_count=1),
        WritePermit("order_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_refs=frozenset({original}),expected_attrs=(("entity_type",order.__tablename__),),max_count=1),
        WritePermit("return_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_refs=frozenset({original}),expected_attrs=(("entity_type",order_kind),("operation","return")),min_count=1,max_count=1),
        WritePermit("request_receipt","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("return",),expected_attrs=(("entity_type",kind.value),("operation","record_return_request")),min_count=1,max_count=1),
    ]
    journal=JournalLayoutBuilder(db)
    if sale:
        (_, prepared_day, taxpayer, _, _, _, reverse_plan, gross, net, tax, tax_info) = prepare_sale_return(
            db,scope.account_id,order.id,cmd.return_date,cmd.items,cmd.red_invoice_id)
        # Same cumulative allocation as allocate_return in the writer. No new
        # return row or journal is consulted, and no prepared allocation is saved.
        allocations=[prepare_return(db,account_id=scope.account_id,order_type=order_kind,order_id=order.id,
            product_id=line["product_id"],return_type=kind.value,return_date=prepared_day.date(),
            quantity=line["quantity"],original_quantity=line["original_quantity"],
            original_cost=line["original_cost"],original_tax=Decimal("0"),
            basis={"source":"return_sale_order","original_move_id":line["original_move_id"],
                   "cost_source":"locked_sale_cost",**tax_info}) for line in reverse_plan]
        from utils import Q2
        from utils.price import ROUND_HALF_UP
        cost=sum((allocation.current_cost for allocation in allocations),Decimal("0")).quantize(Q2,rounding=ROUND_HALF_UP)
        liability,partner,partner_type=ACCOUNTS_RECEIVABLE,order.customer_id or 0,EntityType.CUSTOMER.value
        payload={"partner_id":partner,"total_with_tax":gross,"total_without_tax":net,
                 "tax_amount":tax,"cost_return":cost,"taxpayer_type":taxpayer}
        gl=journal_layout_permits(db,scope,day,financial_type=kind,source_type=kind.value,
                                    source_slot="return",source_payload=payload)
    else:
        _, prepared_day, effective, allocations, _, tax, gross=prepare_purchase_return(
            db,scope.account_id,order.id,cmd.return_date,cmd.items)
        liability,partner,partner_type,debits=(effective["liability"],effective["partner"],
                                              effective["partner_type"],effective["debits"])
        groups=group_purchase_return_costs(db,scope.account_id,order,allocations,debits)
        lines,journal_code,_=journal.build_purchase_return_from_allocations(liability,partner,partner_type,
            gross,groups,effective["vat"],tax)
        gl=_exact_order_journal_permits(db,scope,day,kind,journal_code,lines,source_type=kind.value,source_slot="return")
    prepared_allocations={allocation.product_id:allocation for allocation in allocations}
    original_items={item.product_id:item for item in order.items}
    for row in cmd.items:
        pid,qty=row["product_id"],row["quantity"]
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=pid).one_or_none()
        if product is None or pid not in original_items:
            raise BusinessError(ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":pid})
        ref=RowRef("products",pid)
        if sale:
            permits.append(WritePermit(f"return_item_{pid}","sale_return_items",Operation.INSERT,WriteRole.FACT,
                relation_refs=frozenset({ref}),relation_slots=("return",),expected_attrs=(("quantity_l1",qty),),
                min_count=1,max_count=1))
        if not sale or product.track_inventory_l3:
            allocation=prepared_allocations[pid]
            permits.append(WritePermit(f"allocation_{pid}","return_allocations",Operation.INSERT,WriteRole.FACT,
                relation_refs=frozenset({ref,original}),relation_slots=("return",),
                expected_attrs=(("quantity",qty),("return_type",kind.value),("order_type",order_kind),
                                ("current_cost",allocation.current_cost),("current_tax",allocation.current_tax)),
                min_count=1,max_count=1))
        if not product.track_inventory_l3:continue
        historic=db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=order_kind,
                                                       source_id=order.id,product_id=pid).all()
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=pid).one_or_none()
        if len(historic)!=1 or inv is None:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_stock_move",
                "field_label":"原采购/销售实际唯一库存流水与库存池"})
        permits.extend((
            WritePermit(f"stock_{pid}","stock_moves",Operation.INSERT,WriteRole.FACT,
                relation_refs=frozenset({ref,original}),relation_slots=("return",),
                expected_attrs=(("source_type",order_kind+"_reversal"),("quantity_l1",qty if sale else -qty),
                                ("cause_source_type",kind.value)),min_count=1,max_count=1),
            WritePermit(f"inventory_{pid}","inventory",Operation.UPDATE,WriteRole.DERIVED,
                row_refs=frozenset({RowRef("inventory",inv.id)}),relation_refs=frozenset({ref,original}),
                relation_slots=("return",),fields=frozenset({"quantity_l4","average_cost_l4","total_value_l4","last_updated"}),
                min_count=1,max_count=1),
        ))
    if sale and cmd.red_invoice_id is not None:
        red=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=cmd.red_invoice_id).one_or_none()
        raw=db.query(models.Invoice).filter_by(account_id=scope.account_id,direction=InvoiceDirection.OUT,related_order_type=order_kind,
                 related_order_id=order.id,is_reversed=False).all()
        if len(raw)!=1 or red is None or red.related_original_invoice_id!=raw[0].id:
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={
                "field":"red_invoice_id","field_label":"实际同账原蓝票、红票及销售原单关系"})
        from services.red_invoice import red_covers_original
        for invoice,fields,required in ((red,frozenset({"booked_date_l1"}),1),
                                               (raw[0],frozenset({"is_reversed","reversed_at"}),int(red_covers_original(db,raw[0])))):
            ref=RowRef("invoices",invoice.id)
            permits.extend((
                WritePermit(f"invoice_{invoice.id}","invoices",Operation.UPDATE,WriteRole.SETTLEMENT,
                    row_refs=frozenset({ref}),relation_slots=("return",),fields=fields,min_count=required,max_count=1),
                WritePermit(f"invoice_audit_{invoice.id}","audit_logs",Operation.INSERT,WriteRole.AUDIT,
                    relation_refs=frozenset({ref}),expected_attrs=(("entity_type","invoices"),),max_count=1),
            ))
    permits.extend(gl)
    if partner:
        liability_id=journal.account_id(scope.gl_ledger_id,liability)
        permits.extend(_settlements(db,scope,liability_id,order,sale,partner,partner_type))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),slots,source_refs=frozenset({original}))


def _read(cmd,db,result,scope):
    from models_finance import AccountMove
    sale,order,ret_model,kind=_source(db,cmd,scope)
    ref=result.return_receipt
    doc=db.query(ret_model).filter_by(ledger_id=scope.gl_ledger_id,id=ref["return_id"],original_order_id=order.id).one_or_none()
    if doc is None:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"return_id","field_label":"实际退货原次"})
    move=db.query(AccountMove).filter_by(id=doc.move_id,ledger_id=scope.gl_ledger_id,
                 source_type=kind.value,source_id=doc.id,state=AccountMoveState.POSTED,is_reversal=False).one_or_none()
    if move is None:
        raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"return_move","field_label":"实际原退货凭证"})
    key,fingerprint=return_request_identity(cmd)
    exact=(doc.idempotency_key==key and doc.request_fingerprint==fingerprint and doc.status=="posted"
           and as_business_date(doc.return_date_l1)==as_business_date(cmd.return_date)
           and move.date_l1==as_business_date(cmd.return_date) and move.move_type==kind.value and result.id==order.id)
    return (ResultProof("order",RowRef(order.__tablename__,order.id),scope,exact),
            ResultProof("return",RowRef(ret_model.__tablename__,doc.id),scope,exact),
            ResultProof("voucher",RowRef("account_moves",move.id),scope,exact))


def _observe(db,records,scope):
    import models
    from models_finance import AccountMove,AccountMoveLine,LedgerAccountBalance,SaleReturn,PurchaseReturn

    roots=[r for r in records if r.get("table") in ("sale_returns","purchase_returns") and r.get("operation")=="insert"]
    if not records:return (),()
    if len(roots)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE",detail="退货实际原件未唯一核实"),)
    root=roots[0];sale=root["table"]=="sale_returns"
    ret_model=SaleReturn if sale else PurchaseReturn;kind=EntityType.SALE_RETURN.value if sale else EntityType.PURCHASE_RETURN.value
    order_model=models.SaleOrder if sale else models.PurchaseOrder;order_kind=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value
    ret=db.get(ret_model,root["row_id"])
    order=db.get(order_model,ret.original_order_id) if ret else None
    if ret is None or ret.ledger_id!=scope.gl_ledger_id or order is None or order.account_id!=scope.account_id:
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",root["table"]),)
    verify_gl_ownership(db,scope,ret.ledger_id)
    source,original=RowRef(ret.__tablename__,ret.id),RowRef(order.__tablename__,order.id)
    day=as_business_date(ret.return_date_l1)
    movement=db.get(AccountMove,ret.move_id)
    if movement is None or movement.ledger_id!=scope.gl_ledger_id or movement.source_type!=kind or movement.source_id!=ret.id:
        return (),(ImpactViolation("UNOBSERVED_WRITE","account_moves"),)
    voucher=RowRef("account_moves",movement.id)
    own={ret.__tablename__,order.__tablename__,"inventory","stock_moves","return_allocations","sale_return_items",
         "invoices","document_sequences","audit_logs"}
    journal=tuple(r for r in records if r.get("table") not in own and r.get("table")!="account_partial_reconciles"
                  and not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,errors=observe_journal_posting(db,journal,scope,source_models={kind:(ret_model,ret.__tablename__,"ledger")},
                                       audit_targets={kind:ret.__tablename__,order_kind:order.__tablename__})
    writes,errors=list(writes),list(errors)
    nonzero_accounts={line.ledger_account_id for line in db.query(AccountMoveLine).filter_by(move_id=movement.id)
                      if line.debit_l2 or line.credit_l2}
    actual_updates=set()
    for r in journal:
        if r.get("table")=="ledger_account_balances" and r.get("operation")=="update":
            row=db.get(LedgerAccountBalance,r["row_id"])
            if row:actual_updates.add(row.ledger_account_id)
    if not nonzero_accounts<=actual_updates:
        errors.append(ImpactViolation("MISSING_ACTUAL_BALANCE_EFFECT","ledger_account_balances"))
    extra,errs=_observed_settlement(db,records,scope,movement)
    writes.extend(extra);errors.extend(errs)
    products={i.product_id for i in order.items}
    moved={m.product_id for m in db.query(models.StockMove).filter_by(account_id=scope.account_id,
          cause_source_type=kind,cause_source_id=ret.id,ref_source_id=order.id)}
    for r in records:
        t,i,op=r.get("table"),r.get("row_id"),r.get("operation")
        if t not in own:continue
        if type(i) is not int or i<=0 or op not in ("insert","update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",t or ""));continue
        before,after=r.get("before",{}),r.get("after",{})
        row=RowRef(t,i);role=WriteRole.FACT;related={source,original};attrs=();dates=frozenset({day})
        if t not in (ret.__tablename__,"sale_return_items") and (after.get("account_id")!=scope.account_id or
                 (before and before.get("account_id")!=scope.account_id)):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        if t==ret.__tablename__ and i==ret.id and after.get("ledger_id")==scope.gl_ledger_id:
            if after.get("original_order_id")!=order.id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            attrs=(("idempotency_key",after.get("idempotency_key")),("request_fingerprint",after.get("request_fingerprint")))
            if op=="update" and after.get("move_id")==movement.id:related.add(voucher)
        elif t==order.__tablename__ and i==order.id and op=="update":
            role=WriteRole.SETTLEMENT
        elif t in ("inventory","stock_moves","return_allocations","sale_return_items"):
            pid=after.get("product_id");product=db.get(models.Product,pid)
            if pid not in products or product is None or product.account_id!=scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            related.add(RowRef("products",pid))
            if t=="inventory":
                role=WriteRole.DERIVED
                if pid not in moved:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            elif t=="stock_moves":
                if (after.get("source_type")!=order_kind+"_reversal" or after.get("ref_source_id")!=order.id
                     or after.get("cause_source_type")!=kind or after.get("cause_source_id")!=ret.id):
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                dates=frozenset({_day(after["move_date_l1"])})
                attrs=tuple((k,after.get(k)) for k in ("source_type","cause_source_type","quantity_l1"))
            elif t=="return_allocations":
                if after.get("return_id")!=ret.id or after.get("order_id")!=order.id:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                dates=frozenset({_day(after["return_date"])})
                attrs=tuple((k,after.get(k)) for k in ("return_type","order_type","quantity","current_cost","current_tax"))
            else:
                if after.get("return_id")!=ret.id:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                attrs=(("quantity_l1",after.get("quantity_l1")),)
        elif t=="document_sequences":
            role=WriteRole.DERIVED
            attrs=tuple((k,after.get(k)) for k in ("doc_type","period_key","last_number"))
            if (after.get("doc_type")!=("XT" if sale else "CT") or after.get("period_key")!=day.isoformat()
                    or ret.return_no.rsplit("-",1)[-1]!=f"{after['last_number']:02d}"):
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
        elif t=="invoices" and op=="update":
            role=WriteRole.SETTLEMENT
        elif t=="audit_logs" and op=="insert":
            typ,target=after.get("entity_type"),after.get("entity_id")
            if typ==order.__tablename__ and target==order.id:related.add(original)
            elif typ=="invoices" and type(target) is int:
                invoice=db.get(models.Invoice,target)
                if invoice is None or invoice.account_id!=scope.account_id:
                    errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
                related.add(RowRef("invoices",target))
            else:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            role=WriteRole.AUDIT;dates=frozenset();attrs=(("entity_type",typ),)
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],
                                    frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


RETURN_IMPACT=ImpactDecl(_resolve,_read,_observe,_prior)
