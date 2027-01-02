"""Actual invoice fact effects, shared by canonical invoice and asset-invoice parents."""
from operation_result import EntityType
from dataclasses import replace
from types import SimpleNamespace
import models
from commands.impact_journal import journal_day
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole
from enums import AccountMoveState, CertificationStatus,PaymentMethod
from lineage import reads
from errors import BusinessError,ErrorCode
from services.invoice_partner import resolve_invoice_partner
from models_finance import AccountMove
from domain.invoice_identity import normalize_invoice_no, normalize_invoice_code
from domain.invoice_order_entry import validate_invoice_order_entry
from services.invoice_identity import require_unique_invoice_number
from services.invoice_source import resolve_invoice_source_link
from services.purchase_invoice_supplement import prepare_supplement_adjustment
from services.red_invoice import (require_red_invoice_order_link, prepare_certified_review,
                                  certified_review_evidence)


def _bad(details):return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":details})


def _invoice(db,scope,identity):
    row=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=identity).one_or_none()
    if row is None:raise BusinessError(ErrorCode.INVOICE_NOT_FOUND,data={"invoice_id":identity})
    return row


def _target(cmd):
    if getattr(cmd,"sale_order_action",None)=="link_existing":return EntityType.SALE_ORDER.value,cmd.related_order_id
    if getattr(cmd,"purchase_order_action",None)=="link_existing":return EntityType.PURCHASE_ORDER.value,cmd.related_order_id
    return getattr(cmd,"related_order_type",None),getattr(cmd,"related_order_id",None)


def _attachment_permit(db,scope,ref,slot,*,existing=None):
    from models_attachments import BusinessPdfOriginal
    from services.attachments import PDF_REF
    if not ref or not ref.startswith(PDF_REF) or (existing and ref==existing.pdf_path):return ()
    identity=ref[len(PDF_REF):]
    row=db.query(BusinessPdfOriginal).filter_by(account_id=scope.account_id,ledger_uid=scope.ledger_uid,id=identity).one_or_none()
    if row is None or row.uploader_id!=int(scope.authenticated_user_id) or row.invoice_id is not None:
        raise _bad("发票原件实际所属账套、上传人或当前绑定状态不符")
    return (WritePermit("pdf_original_bind","business_pdf_originals",Operation.UPDATE,WriteRole.EVIDENCE,
                 row_refs=frozenset({RowRef("business_pdf_originals",identity)}),relation_slots=(slot,),
                 fields=frozenset({"invoice_id"}),min_count=1,max_count=1),)


def _red_line_refs(cmd,db,scope,original):
    if original is None:return [None]*len(cmd.items or [])
    from services.red_invoice import prepare_red_invoice
    prep=prepare_red_invoice(db,account_id=scope.account_id,original_invoice=original,items=cmd.items or [],
        header_net=cmd.amount_without_tax,header_tax=cmd.tax_amount,header_gross=cmd.amount_with_tax,
        change_type=cmd.change_type,change_date=cmd.change_date,original_business_date=cmd.original_business_date,
        review_status=cmd.review_status,review_reason=cmd.review_reason,exclude_invoice_id=None)
    return [line.get("original_invoice_item_id") for line in prep["normalized_lines"]]


def invoice_insert_permits(cmd,db,scope,*,day,invoice_slot=EntityType.INVOICE.value,original=None,financial=True):
    role=WriteRole.FACT if financial else WriteRole.EVIDENCE
    original_ref=frozenset({RowRef("invoices",original.id)}) if original else frozenset()
    permits=[
        WritePermit("invoice_insert","invoices",Operation.INSERT,role,result_slot=invoice_slot,
            relation_refs=original_ref,expected_attrs=(("invoice_no",normalize_invoice_no(cmd.invoice_no)),
              ("invoice_code",normalize_invoice_code(cmd.invoice_code) or ""),("direction",cmd.direction),("invoice_type",cmd.invoice_type),
              ("is_red_invoice",bool(cmd.is_red_invoice))),min_count=1,max_count=1),
        WritePermit("invoice_link","invoices",Operation.UPDATE,role,row_slot=invoice_slot,relation_refs=original_ref,
            fields=frozenset({"related_order_id","related_order_type","review_status_l1","pdf_path"}),max_count=2),
        WritePermit("invoice_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=(invoice_slot,),
            expected_attrs=(("entity_type",EntityType.INVOICE.value),("operation","create")),min_count=1,max_count=1),
        WritePermit("invoice_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=(invoice_slot,),
            expected_attrs=(("entity_type","invoices"),),max_count=3)]
    line_refs=_red_line_refs(cmd,db,scope,original)
    for i,(raw,original_id) in enumerate(zip(cmd.items or [],line_refs)):
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=raw["product_id"]).one_or_none()
        if product is None:
            # 与订单实际商品查找复用同一错误契约；外账商品对当前账本仍不可见。
            raise BusinessError(ErrorCode.PRODUCT_NOT_FOUND,data={"product_id":raw["product_id"]})
        refs={RowRef("products",product.id)}
        if original_id:
            item=db.query(models.InvoiceItem).filter_by(id=original_id,invoice_id=original.id).one_or_none()
            if item is None or item.product_id!=product.id:raise _bad("红票原行关系不符")
            refs.add(RowRef("invoice_items",item.id))
        permits.append(WritePermit(f"invoice_item_{i}","invoice_items",Operation.INSERT,role,
            relation_refs=frozenset(refs),relation_slots=(invoice_slot,),
            expected_attrs=(("quantity_l1",raw["quantity"]),("original_invoice_item_id",original_id)),min_count=1,max_count=1))
    permits.extend(_attachment_permit(db,scope,getattr(cmd,"pdf_path",None),invoice_slot))
    return tuple(permits)


def _discrepancy_permits(db,scope,order,invoice_slot,gross,invoice_id=None):
    if not isinstance(order,models.PurchaseOrder) or gross==order.total_price_l1:return ()
    if invoice_id and db.query(models.PurchaseInvoiceDiscrepancy.id).filter_by(account_id=scope.account_id,
        invoice_id=invoice_id,purchase_order_id=order.id).first():return ()
    ref=RowRef("purchase_orders",order.id)
    return (WritePermit("purchase_discrepancy","purchase_invoice_discrepancies",Operation.INSERT,WriteRole.EVIDENCE,
            relation_refs=frozenset({ref}),relation_slots=(invoice_slot,),result_slot="discrepancy",
            expected_attrs=(("invoice_total_l1",gross),("purchase_total_l1",order.total_price_l1),
                            ("difference_l1",gross-order.total_price_l1)),min_count=1,max_count=1),
            WritePermit("discrepancy_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("discrepancy",),
            expected_attrs=(("entity_type","purchase_invoice_discrepancy"),("operation","create")),min_count=1,max_count=1))


def _projection(cmd,invoice=None,*,target=None):
    def get(a,b=None):
        v=getattr(cmd,a,None)
        return v if v is not None else getattr(invoice,b or a,None) if invoice else None
    return SimpleNamespace(id=invoice.id if invoice else None,account_id=cmd.account_id,
        direction=get("direction"),invoice_type=get("invoice_type"),is_red_invoice=get("is_red_invoice"),certification_status_l3=get("certification_status","certification_status_l3"),
        certification_date_l3=get("certification_date","certification_date_l3"),issue_date_l1=get("issue_date","issue_date_l1"),
        related_order_type=target[0] if target else get("related_order_type"),related_order_id=target[1] if target else get("related_order_id"),
        amount_with_tax_l1=get("amount_with_tax","amount_with_tax_l1"),tax_amount_l1=get("tax_amount","tax_amount_l1"),
        amount_without_tax_l1=get("amount_without_tax","amount_without_tax_l1"),counterparty_name=get("counterparty_name"),
        buyer_name=get("buyer_name"))


def _valid_cert_date(inv):
    if inv.certification_status_l3==CertificationStatus.CERTIFIED:
        from policy.business_date import require_business_date_reached
        if not inv.certification_date_l3 or inv.direction!="in" or inv.invoice_type!="special":
            raise _bad("认证事实必须是进项专票及明确实际认证日期")
        day=journal_day(inv.certification_date_l3)
        if day<journal_day(inv.issue_date_l1):raise _bad("认证日期不得早于实际开票日")
        require_business_date_reached(day)
        return day
    return None


def validate_create_invoice(cmd,db):
    no=normalize_invoice_no(cmd.invoice_no);code=normalize_invoice_code(cmd.invoice_code) or ""
    require_unique_invoice_number(db,cmd.account_id,no,code)
    if not cmd.issue_date:raise _bad("必须明确票面实际开票日期")
    from policy.business_date import require_business_date_reached
    require_business_date_reached(journal_day(cmd.issue_date))
    _valid_cert_date(_projection(cmd))
    if not cmd.is_red_invoice and (cmd.sale_order_action=="auto_create" or cmd.purchase_order_action=="auto_create"):
        if not cmd.business_date:raise _bad("自动建单须明确真实交易日期")
        if cmd.direction=="in":
            validate_invoice_order_entry(cmd.business_date,cmd.payment_method,require_payment_method=True)
        if cmd.direction=="in" and not (cmd.confirmed_business and cmd.confirmed_business.get("purpose") or cmd.purpose):
            raise _bad("自动采购须明确实际采购用途")
        resolve_invoice_partner(db,cmd.account_id,cmd.direction,cmd.counterparty_name,cmd.confirmed_business,cmd.partner_id)


def _create_plan(cmd,db,scope):
    validate_create_invoice(cmd,db)
    day=journal_day(cmd.issue_date);original=_invoice(db,scope,cmd.related_original_invoice_id) if cmd.is_red_invoice else None
    financial=not cmd.is_red_invoice
    if original is not None:
        require_red_invoice_order_link(original,cmd.related_order_type,cmd.related_order_id)
    permits=list(invoice_insert_permits(cmd,db,scope,day=day,original=original,financial=financial))
    if not financial:
        refs={RowRef("invoices",original.id)}
        linked=resolve_invoice_source_link(db,scope.account_id,cmd.related_order_type,cmd.related_order_id)
        if linked is not None:
            ref=RowRef(linked.__tablename__,linked.id)
            refs.add(ref)
            permits=[replace(p,relation_refs=p.relation_refs|{ref}) if p.name=="invoice_link" else p for p in permits]
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.EVIDENCE,frozenset(),tuple(permits),frozenset({EntityType.INVOICE.value}),
            no_financial_effect_reason="未正式入账红票只登记原蓝票/原行证据及复核状态，正式ReverseInvoice才允许财务和税务影响",
            source_refs=frozenset(refs))
    dates={day};slots={EntityType.INVOICE.value};children=[];child_sources=[];dynamic=[]
    target=_target(cmd); linked=resolve_invoice_source_link(db,scope.account_id,*target)
    if linked:
        if isinstance(linked,models.SaleOrder):
            from crud.invoice_linkage import validate_link_target
            validate_link_target(db,scope.account_id,EntityType.SALE_ORDER.value,linked.id,
                invoice=_projection(cmd,target=target),counterparty_name=cmd.counterparty_name,
                confirmed_business=cmd.confirmed_business,sale_partner_id=cmd.partner_id)
        refs=frozenset({RowRef(linked.__tablename__,linked.id)})
        permits=[replace(p,relation_refs=p.relation_refs|refs) if p.name=="invoice_link" else p for p in permits]
        # Only the actual purchase link action causes discrepancy evidence.
        if cmd.purchase_order_action=="link_existing":
            difference=_discrepancy_permits(db,scope,linked,EntityType.INVOICE.value,cmd.amount_with_tax)
            if difference:permits.extend(difference);slots.add("discrepancy")
            projected=_projection(cmd,target=target)
            if prepare_supplement_adjustment(db,scope.account_id,projected):
                children.append("PostInvoiceSupplement");dynamic.append(("PostInvoiceSupplement",EntityType.INVOICE.value))
                child_sources.append(("PostInvoiceSupplement",RowRef(linked.__tablename__,linked.id)))
    if cmd.sale_order_action=="auto_create" or cmd.purchase_order_action=="auto_create":
        dates.add(journal_day(cmd.business_date));children.append("CreateOrder");dynamic.append(("CreateOrder",EntityType.INVOICE.value));slots.add("order")
        if cmd.direction=="in" and cmd.payment_method==PaymentMethod.PRIVATE_ADVANCE:
            if cmd.advance_date is None:raise _bad("个人垫付实际日期必须明确")
            dates.add(journal_day(cmd.advance_date));children.append("CreatePersonalAdvance");slots.update(("order_voucher","advance"))
            dynamic.extend((("CreatePersonalAdvance","order"),("CreatePersonalAdvance","order_voucher")))
    cert=_valid_cert_date(_projection(cmd))
    if cert:dates.add(cert)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset(dates),tuple(permits),frozenset(slots),
        children=frozenset(children),required_children=frozenset(children),required_child_counts=tuple((n,1) for n in children),
        required_child_sources=tuple(child_sources),required_child_source_slots=tuple(dynamic))


def _discrepancy_proof(db,scope,invoice):
    rows=db.query(models.PurchaseInvoiceDiscrepancy).filter_by(account_id=scope.account_id,invoice_id=invoice.id,
        purchase_order_id=invoice.related_order_id).all()
    if not rows:return None
    if len(rows)!=1:raise _bad("原票差额证据不唯一")
    r=rows[0]
    return ResultProof("discrepancy",RowRef(r.__tablename__,r.id),scope,True,
        r.invoice_total_l1==invoice.amount_with_tax_l1 and r.difference_l1==r.invoice_total_l1-r.purchase_total_l1)


@reads(models.PersonalAdvance.paid_amount_l4)
def _read_create(cmd,db,result,scope):
    row=_invoice(db,scope,result.id)
    exact=(row.invoice_no==normalize_invoice_no(cmd.invoice_no) and (row.invoice_code or "")==(normalize_invoice_code(cmd.invoice_code) or "")
        and row.direction==cmd.direction and row.invoice_type==cmd.invoice_type and row.is_red_invoice==cmd.is_red_invoice
        and row.amount_with_tax_l1==cmd.amount_with_tax and row.tax_amount_l1==cmd.tax_amount and row.amount_without_tax_l1==cmd.amount_without_tax
        and journal_day(row.issue_date_l1)==journal_day(cmd.issue_date))
    proofs=[ResultProof(EntityType.INVOICE.value,RowRef("invoices",row.id),scope,True,exact)]
    if cmd.is_red_invoice:
        original=_invoice(db,scope,row.related_original_invoice_id)
        require_red_invoice_order_link(original,row.related_order_type,row.related_order_id)
        proof=proofs[0];proofs[0]=ResultProof(proof.slot,proof.ref,scope,True,
            exact and row.related_original_invoice_id==cmd.related_original_invoice_id and row.booked_date_l1 is None
            and (row.related_order_type,row.related_order_id)==(cmd.related_order_type,cmd.related_order_id))
        return tuple(proofs)
    linked=resolve_invoice_source_link(db,scope.account_id,row.related_order_type,row.related_order_id)
    if cmd.purchase_order_action=="link_existing" and linked and row.amount_with_tax_l1!=linked.total_price_l1:
        p=_discrepancy_proof(db,scope,row)
        if p is None:raise _bad("应有原采购差额证据缺失")
        proofs.append(p)
    if cmd.sale_order_action=="auto_create" or cmd.purchase_order_action=="auto_create":
        if linked is None or linked.source_invoice_id!=row.id:raise _bad("实际发票未回连唯一真实原单")
        proofs.append(ResultProof("order",RowRef(linked.__tablename__,linked.id),scope,True,linked.auto_generated_from==row.invoice_no))
        if cmd.direction=="in" and cmd.payment_method==PaymentMethod.PRIVATE_ADVANCE:
            moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.PURCHASE_ORDER.value,
                source_id=linked.id,state=AccountMoveState.POSTED,is_reversal=False).all()
            advances=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,settled_entity_type="purchase_order",
                settled_entity_id=linked.id,is_reversed=False).all()
            if len(moves)!=1 or len(advances)!=1:raise _bad("实际原采购凭证与原个人垫付未唯一核实")
            # 关联采购只派生垫付明细：原采购已承载2241，不应另记一张垫付凭证。
            from account_codes import BANK_DEPOSITS, CASH_ON_HAND, OTHER_PAYABLES
            from decimal import Decimal
            from services.personal_advance_link import _advance_debit_code, _posted_journal_rows, posted_original_move

            pa=advances[0]
            move=moves[0]
            actual=posted_original_move(db,scope.account_id,EntityType.PURCHASE_ORDER.value,linked.id)
            rows=_posted_journal_rows(db,scope.account_id,EntityType.PURCHASE_ORDER.value,linked.id)
            credit_2241=sum((cr-dr for code,dr,cr in rows or () if code.startswith(OTHER_PAYABLES)),Decimal("0"))
            uses_company_funds=any((dr or cr) for code,dr,cr in rows or ()
                                   if code.startswith((CASH_ON_HAND,BANK_DEPOSITS)))
            debit_code=_advance_debit_code(rows) if rows else None
            exact_voucher=bool(actual is not None and actual.id==move.id and rows
                               and len(rows)==len(move.line_ids)
                               and move.date_l1==journal_day(linked.purchase_date_l1)
                               and linked.payment_method==PaymentMethod.PRIVATE_ADVANCE
                               and credit_2241==linked.total_price_l1 and not uses_company_funds)
            own_posting=db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,
                source_type=EntityType.PERSONAL_ADVANCE.value,source_id=pa.id).first()
            from services.repayment_facts import active_allocated_for_advance
            allocated = active_allocated_for_advance(db, scope.account_id, pa.id)
            exact_advance=bool(exact_voucher and debit_code is not None and own_posting is None
                               and pa.advancer_name==(cmd.advancer_name or "").strip()
                               and journal_day(pa.advance_date_l1)==journal_day(cmd.advance_date)
                               and pa.amount_l1 is None and pa.amount_l2==linked.total_price_l1
                               and pa.debit_account_code==debit_code
                               and allocated==0 and pa.paid_amount_l4==allocated and pa.repayment_status=="unpaid")
            proofs.extend((ResultProof("order_voucher",RowRef("account_moves",move.id),scope,True,exact_voucher),
                ResultProof("advance",RowRef("personal_advances",pa.id),scope,True,exact_advance)))
    return tuple(proofs)


def _unverified_invoice_effects(records):
    # A physical observer may report unresolved_dml without a row identity or
    # before/after values. Never turn that missing evidence into a 500 or a
    # successful invoice transaction.
    return tuple(ImpactViolation("UNOBSERVED_WRITE",r.get("table"),
        detail=f"发票实际写入未核实：{r.get('reason') or '未提供原因'}")
        for r in records if (r.get("operation") not in ("insert","update","delete")
            or r.get("row_id") is None or not isinstance(r.get("table"),str)
            or not isinstance(r.get("before"),dict) or not isinstance(r.get("after"),dict)
            or "changed_fields" not in r))


def observe_invoice_effects(db,records,scope,*,financial=True,root_ids=None):
    from models_attachments import BusinessPdfOriginal
    owner_tables={"invoices","invoice_items","operation_logs","audit_logs","business_pdf_originals","purchase_invoice_discrepancies"}
    if not records:return (),()
    unresolved=_unverified_invoice_effects(records)
    if unresolved:return (),unresolved
    roots=set(root_ids or ())
    roots.update(r["row_id"] for r in records if r["table"]=="invoices")
    if not roots:
        roots.update(r["after"].get("entity_id") for r in records if r["table"]=="operation_logs" and r["after"].get("entity_type")==EntityType.INVOICE.value)
    writes,errors=[],[]
    invoice_rows={i:db.query(models.Invoice).filter_by(id=i,account_id=scope.account_id).one_or_none() for i in roots if i}
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"]
        if t not in owner_tables:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t));continue
        row=RowRef(t,i);facts=r["before"] if op=="delete" else r["after"]
        role=WriteRole.FACT if financial else WriteRole.EVIDENCE;related=set();attrs=();dates=frozenset()
        if t=="invoices":
            inv=invoice_rows.get(i)
            if inv is None or facts.get("account_id")!=scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            if inv.related_original_invoice_id:
                original=db.get(models.Invoice,inv.related_original_invoice_id)
                if original is None or original.account_id!=scope.account_id:
                    errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
                related.add(RowRef("invoices",original.id))
            if inv.related_order_id:
                linked=resolve_invoice_source_link(db,scope.account_id,inv.related_order_type,inv.related_order_id)
                if linked:related.add(RowRef(linked.__tablename__,linked.id))
            attrs=tuple((k,facts.get(k)) for k in ("invoice_no","invoice_code","direction","invoice_type","is_red_invoice"))
        elif t=="invoice_items":
            inv=invoice_rows.get(facts.get("invoice_id"))
            product=db.get(models.Product,facts.get("product_id"))
            if inv is None or product is None or product.account_id!=scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            related={RowRef("invoices",inv.id),RowRef("products",product.id)}
            original_id=facts.get("original_invoice_item_id")
            if original_id:
                item=db.get(models.InvoiceItem,original_id)
                if item is None or item.invoice_id!=inv.related_original_invoice_id or item.product_id!=product.id:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                related.add(RowRef("invoice_items",item.id))
            attrs=(("quantity_l1",facts.get("quantity_l1")),("original_invoice_item_id",original_id))
        elif t=="business_pdf_originals":
            item=db.get(BusinessPdfOriginal,i)
            if item is None or item.account_id!=scope.account_id or item.ledger_uid!=scope.ledger_uid or item.invoice_id not in invoice_rows:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            related={RowRef("invoices",item.invoice_id)};role=WriteRole.EVIDENCE
        elif t=="purchase_invoice_discrepancies":
            item=db.get(models.PurchaseInvoiceDiscrepancy,i)
            if item is None or item.account_id!=scope.account_id or item.invoice_id not in invoice_rows:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
            order=resolve_invoice_source_link(db,scope.account_id,EntityType.PURCHASE_ORDER.value,item.purchase_order_id)
            related={RowRef("invoices",item.invoice_id),RowRef(order.__tablename__,order.id)};role=WriteRole.EVIDENCE
            attrs=tuple((k,facts.get(k)) for k in ("invoice_total_l1","purchase_total_l1","difference_l1"))
        elif t in ("operation_logs","audit_logs") and op=="insert" and facts.get("account_id")==scope.account_id:
            role=WriteRole.AUDIT;kind=facts.get("entity_type");identity=facts.get("entity_id")
            if kind in (EntityType.INVOICE.value,"invoices") and identity in invoice_rows:
                related={RowRef("invoices",identity)}
            elif kind=="purchase_invoice_discrepancy":
                item=db.get(models.PurchaseInvoiceDiscrepancy,identity)
                if item is None or item.account_id!=scope.account_id or item.invoice_id not in invoice_rows:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                related={RowRef("purchase_invoice_discrepancies",identity)}
            else:errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            attrs=(("entity_type",kind),("operation",facts.get("operation"))) if t=="operation_logs" else (("entity_type",kind),)
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",t,row));continue
        if role is WriteRole.FACT:
            inv=invoice_rows.get(i) if t=="invoices" else invoice_rows.get(facts.get("invoice_id"))
            if inv is None:errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            actual=facts.get("issue_date_l1") if t=="invoices" else inv.issue_date_l1
            date_set={journal_day(actual)}
            if t=="invoices" and inv.certification_status_l3==CertificationStatus.CERTIFIED and inv.certification_date_l3:
                cert_fields={"certification_status_l3","certification_date_l3"}
                if op=="update" and r["changed_fields"] and r["changed_fields"]<=cert_fields:
                    date_set={journal_day(inv.certification_date_l3)}
                elif op=="insert" or bool(r["changed_fields"]&cert_fields):date_set.add(journal_day(inv.certification_date_l3))
            dates=frozenset(date_set)
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


def _observe_create(db,records,scope):
    invoices=[db.get(models.Invoice,r["row_id"]) for r in records if r["table"]=="invoices" and r["operation"]=="insert"]
    return observe_invoice_effects(db,records,scope,financial=not(bool(invoices) and all(i and i.is_red_invoice for i in invoices)))


CREATE_INVOICE_IMPACT=ImpactDecl(_create_plan,_read_create,_observe_create)


# Edits of notes/attachments and unposted red facts do not retroactively post.
_EDIT_MAP={"invoice_no":"invoice_no","invoice_code":"invoice_code","direction":"direction","invoice_type":"invoice_type",
    "amount_without_tax":"amount_without_tax_l1","tax_amount":"tax_amount_l1","amount_with_tax":"amount_with_tax_l1",
    "counterparty_name":"counterparty_name","issue_date":"issue_date_l1","pdf_path":"pdf_path",
    "certification_status":"certification_status_l3","certification_date":"certification_date_l3",
    "related_order_id":"related_order_id","related_order_type":"related_order_type","notes":"notes","image_url":"image_url",
    "change_type":"change_type_l1","original_business_date":"original_business_date_l1","change_date":"change_date_l1",
    "review_status":"review_status_l1","review_reason":"review_reason_l1"}
_FINANCIAL_FIELDS=frozenset(set(_EDIT_MAP.values())-{"pdf_path","notes","image_url","review_reason_l1"}|{"tax_rate_l1"})


def invoice_financial_intent(cmd):
    return bool(getattr(cmd,"tax_rate_provided",False) or getattr(cmd,"items",None) is not None or
        any(getattr(cmd,k,None) is not None for k,v in _EDIT_MAP.items() if v in _FINANCIAL_FIELDS))


def _existing(cmd,db):
    invoice=db.query(models.Invoice).filter_by(account_id=cmd.account_id,id=cmd.invoice_id).one_or_none()
    if invoice is None:raise BusinessError(ErrorCode.INVOICE_NOT_FOUND,data={"invoice_id":cmd.invoice_id})
    return invoice


def invoice_update_dates(cmd,db):
    inv=_existing(cmd,db)
    if not invoice_financial_intent(cmd) or (inv.is_red_invoice and inv.booked_date_l1 is None):return None
    changed={v for k,v in _EDIT_MAP.items() if getattr(cmd,k,None) is not None and v in _FINANCIAL_FIELDS}
    if not cmd.tax_rate_provided and cmd.items is None and changed<={"certification_status_l3","certification_date_l3"}:
        return cmd.certification_date or inv.certification_date_l3
    return inv.issue_date_l1,cmd.issue_date,cmd.certification_date


def is_certified_review_request(cmd, invoice):
    # The requested approval is deliberately separate from any line/header edit.
    return (invoice.is_red_invoice and cmd.review_status == "confirmed"
            and cmd.items is None and not cmd.tax_rate_provided
            and all(getattr(cmd, key, None) is None for key in _EDIT_MAP
                    if key not in ("review_status", "review_reason")))



def certified_review_key(cmd, db):
    inv = _existing(cmd, db)
    if not is_certified_review_request(cmd, inv) or not isinstance(cmd.review_reason, str):
        return None
    from ledger_authority import actual_auth_scope
    scope = actual_auth_scope(db, cmd.account_id, write=False)
    return (scope.ledger_uid, scope.authenticated_user_id, inv.id, cmd.review_reason.strip())


def replay_certified_review(cmd, db):
    inv = _existing(cmd, db)
    if not is_certified_review_request(cmd, inv) or inv.review_status_l1 != "confirmed":
        return None
    from ledger_authority import actual_auth_scope
    scope = actual_auth_scope(db, cmd.account_id, write=False)
    proof = certified_review_evidence(db, scope, inv)
    if (scope.session_kind != "browser" or not isinstance(cmd.review_reason, str)
            or proof["basis"] != cmd.review_reason.strip()
            or proof["reviewer_user_id"] != scope.authenticated_user_id):
        raise BusinessError(ErrorCode.RED_INVOICE_REVIEW_REQUIRED, data={
            "invoice_no": inv.invoice_no, "reason": "原复核已完成；本次依据或实际操作人不同，不重复改写"})
    return inv


def validate_update_invoice(cmd,db):
    inv=_existing(cmd,db)
    if is_certified_review_request(cmd, inv):
        from ledger_authority import actual_auth_scope
        prepare_certified_review(db, actual_auth_scope(db, cmd.account_id, write=False), inv, cmd.review_reason)
        return
    if inv.booked_date_l1 is not None and invoice_financial_intent(cmd):
        raise _bad("已经正式冲红的原始红票不得直接重写")
    projected=_projection(cmd,inv)
    if projected.certification_status_l3==CertificationStatus.CERTIFIED:_valid_cert_date(projected)
    # On an editable invoice, the requested relationship must use the same
    # target validation and error contract as the handler. Planning happens
    # first; the internal source lookup below remains strict for historical
    # relationships and must not turn a missing user-selected target into a
    # misleading "source outside current ledger" validation error.
    from posted_document_guards import can_edit_invoice
    if can_edit_invoice(inv) and inv.is_red_invoice and invoice_financial_intent(cmd):
        original=db.query(models.Invoice).filter_by(account_id=cmd.account_id,
            id=inv.related_original_invoice_id,is_red_invoice=False).one_or_none()
        if original is None:
            raise BusinessError(ErrorCode.INVOICE_NOT_FOUND,data={"invoice_id":inv.related_original_invoice_id})
        require_red_invoice_order_link(original,projected.related_order_type,projected.related_order_id)
    if can_edit_invoice(inv) and (cmd.related_order_type is not None or cmd.related_order_id is not None):
        typ,identity=projected.related_order_type,projected.related_order_id
        if (typ is None)!=(identity is None):
            raise _bad("关联单据类型和 ID 必须同时提供；不能只更新其中一项")
        if typ is not None and type(identity) is int and identity>0:
            from crud.invoice_linkage import validate_link_target
            validate_link_target(db,cmd.account_id,typ,identity)


def _update_plan(cmd,db,scope):
    inv=_invoice(db,scope,cmd.invoice_id);ref=RowRef("invoices",inv.id)
    if replay_certified_review(cmd, db) is not None:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),
            frozenset({EntityType.INVOICE.value}),proven_replay_refs=((EntityType.INVOICE.value,ref),),
            source_refs=frozenset({ref}),no_financial_effect_reason="实际同一人工复核已完成，只读原回执")
    validate_update_invoice(cmd,db)
    projected=_projection(cmd,inv);financial=invoice_financial_intent(cmd) and not(inv.is_red_invoice and inv.booked_date_l1 is None)
    role=WriteRole.FACT if financial else WriteRole.EVIDENCE
    fields={v for k,v in _EDIT_MAP.items() if getattr(cmd,k,None) is not None}
    if cmd.tax_rate_provided:fields.add("tax_rate_l1")
    if inv.is_red_invoice and invoice_financial_intent(cmd):
        fields.update(("change_type_l1","original_business_date_l1","change_date_l1","review_status_l1","review_reason_l1"))
    permitted=[
        WritePermit("invoice_update_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
          expected_attrs=(("entity_type",EntityType.INVOICE.value),("operation","update")),min_count=1,max_count=1),
        WritePermit("invoice_update_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
          expected_attrs=(("entity_type","invoices"),),max_count=3)]
    if fields:
        permitted.append(WritePermit("invoice_update","invoices",Operation.UPDATE,role,row_refs=frozenset({ref}),
          fields=frozenset(fields),max_count=4))
    permitted.extend(_attachment_permit(db,scope,cmd.pdf_path,EntityType.INVOICE.value,existing=inv))
    date_fields=fields&_FINANCIAL_FIELDS
    only_cert=cmd.items is None and bool(date_fields) and date_fields<={"certification_status_l3","certification_date_l3"}
    dates=({journal_day(inv.issue_date_l1),journal_day(projected.issue_date_l1)} if financial and not only_cert else set())
    if financial and projected.certification_date_l3:dates.add(journal_day(projected.certification_date_l3))
    if cmd.items is not None:
        for old in inv.items:
            permitted.append(WritePermit(f"old_invoice_line_{old.id}","invoice_items",Operation.DELETE,role,
                row_refs=frozenset({RowRef("invoice_items",old.id)}),relation_refs=frozenset({ref}),min_count=1,max_count=1))
        for i,item in enumerate(cmd.items):
            product=db.query(models.Product).filter_by(account_id=scope.account_id,id=item["product_id"]).one_or_none()
            if product is None:raise _bad("票面商品不属于当前账套")
            refs={RowRef("products",product.id),ref};original_id=item.get("original_invoice_item_id")
            if original_id:
                old=db.query(models.InvoiceItem).filter_by(id=original_id,invoice_id=inv.related_original_invoice_id).one_or_none()
                if old is None or old.product_id!=product.id:raise _bad("红票变更原行不一致")
                refs.add(RowRef("invoice_items",old.id))
            permitted.append(WritePermit(f"new_invoice_line_{i}","invoice_items",Operation.INSERT,role,
                  relation_refs=frozenset(refs),expected_attrs=(("quantity_l1",item["quantity"]),("original_invoice_item_id",original_id)),
                  min_count=1,max_count=1))
    linked=resolve_invoice_source_link(db,scope.account_id,projected.related_order_type,projected.related_order_id)
    slots={EntityType.INVOICE.value};child_sources=[];children=frozenset()
    cmd.expected_discrepancy=False
    changed_link=projected.related_order_type!=inv.related_order_type or projected.related_order_id!=inv.related_order_id
    if financial and isinstance(linked,models.SaleOrder) and not inv.is_red_invoice and changed_link:
        from crud.invoice_linkage import validate_link_target
        validate_link_target(db,scope.account_id,EntityType.SALE_ORDER.value,linked.id,
            invoice=projected,counterparty_name=projected.counterparty_name,exclude_invoice_id=inv.id)
    if financial and linked is not None and (changed_link or cmd.related_order_id is not None):
        discrepancy=_discrepancy_permits(db,scope,linked,EntityType.INVOICE.value,projected.amount_with_tax_l1,invoice_id=inv.id)
        if discrepancy:permitted.extend(discrepancy);slots.add("discrepancy");cmd.expected_discrepancy=True
    if financial and linked is not None and prepare_supplement_adjustment(db,scope.account_id,projected):
        children=frozenset({"PostInvoiceSupplement"});dates.add(journal_day(projected.issue_date_l1))
        child_sources=[("PostInvoiceSupplement",ref),("PostInvoiceSupplement",RowRef(linked.__tablename__,linked.id))]
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING if financial else ImpactKind.EVIDENCE,
      frozenset(dates),tuple(permitted),frozenset(slots),source_refs=frozenset({ref}),
      children=children,required_children=children,required_child_counts=(("PostInvoiceSupplement",1),) if children else (),
      required_child_sources=tuple(child_sources),no_financial_effect_reason="" if financial else "只更正实际备注/附件或未入账红票证据，不触碰已经过账财务")


def _read_update(cmd,db,result,scope):
    row=_invoice(db,scope,cmd.invoice_id)
    exact=result.id==row.id
    if is_certified_review_request(cmd, row):
        proof = certified_review_evidence(db, scope, row)
        exact = exact and (proof["basis"] == cmd.review_reason.strip()
                           and proof["reviewer_user_id"] == scope.authenticated_user_id)
    for requested,target in _EDIT_MAP.items():
        value=getattr(cmd,requested,None)
        if value is None or requested in ("review_status","review_reason","change_type","original_business_date","change_date"):continue
        actual=getattr(row,target)
        if requested=="invoice_no":value=normalize_invoice_no(value)
        if requested=="invoice_code":value=normalize_invoice_code(value) or ""
        if requested in ("issue_date","certification_date"):
            exact=exact and journal_day(actual)==journal_day(value)
        else:exact=exact and actual==value
    if cmd.tax_rate_provided:exact=exact and row.tax_rate_l1==cmd.tax_rate
    if cmd.items is not None:
        expected=sorted((i["product_id"],i["quantity"],i.get("original_invoice_item_id") or 0) for i in cmd.items)
        exact=exact and expected==sorted((i.product_id,i.quantity_l1,i.original_invoice_item_id or 0) for i in row.items)
    proofs=[ResultProof(EntityType.INVOICE.value,RowRef("invoices",row.id),scope,True,exact)]
    if getattr(cmd,"expected_discrepancy",False):
        p=_discrepancy_proof(db,scope,row)
        if p is None:raise _bad("实际关联差额证据缺失")
        proofs.append(p)
    return tuple(proofs)


def _observe_update(db,records,scope):
    unresolved=_unverified_invoice_effects(records)
    if unresolved:return (),unresolved
    financial=False
    for r in records:
        if r["table"]=="invoices":
            row=db.get(models.Invoice,r["row_id"])
            if row and not(row.is_red_invoice and row.booked_date_l1 is None) and (r["changed_fields"]&_FINANCIAL_FIELDS):
                financial=True
        elif r["table"]=="invoice_items":
            facts=r["before"] if r["operation"]=="delete" else r["after"]
            inv=db.get(models.Invoice,facts.get("invoice_id"))
            if inv and not(inv.is_red_invoice and inv.booked_date_l1 is None):financial=True
    return observe_invoice_effects(db,records,scope,financial=financial)


UPDATE_INVOICE_IMPACT=ImpactDecl(_update_plan,_read_update,_observe_update)


def certify_replay(cmd,db):
    if cmd.certification_date is None:return None
    inv=_existing(cmd,db)
    if inv.certification_date_l3 is None:return None
    if inv.certification_status_l3==CertificationStatus.CERTIFIED and journal_day(inv.certification_date_l3)==journal_day(cmd.certification_date):
        return inv
    raise BusinessError(ErrorCode.READONLY_DATA,data={"details":"原已确认认证日期与重试不同；不要修改原次或重复认证"})


def validate_certify_invoice(cmd,db):
    inv=_existing(cmd,db)
    if inv.direction!="in" or inv.invoice_type!="special" or inv.is_red_invoice or inv.is_reversed or inv.booked_date_l1 is not None:
        raise _bad("仅同账未红冲的真实进项专票可以新登记认证")
    if cmd.certification_date is None:raise _bad("必须明确实际认证日期")
    projected=_projection(cmd,inv);projected.certification_status_l3=CertificationStatus.CERTIFIED
    _valid_cert_date(projected)


def _cert_plan(cmd,db,scope):
    inv=_invoice(db,scope,cmd.invoice_id);ref=RowRef("invoices",inv.id)
    if certify_replay(cmd,db) is not None:
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.READ_ONLY,frozenset(),(),frozenset({EntityType.INVOICE.value}),
            proven_replay_refs=((EntityType.INVOICE.value,ref),),source_refs=frozenset({ref}),
            no_financial_effect_reason="原发票已以同一实际认证日期登记，只返回原状态，不再入账")
    validate_certify_invoice(cmd,db)
    projected=_projection(cmd,inv);projected.certification_status_l3=CertificationStatus.CERTIFIED
    cert_day=_valid_cert_date(projected);dates={cert_day}
    permits=(WritePermit("certify_invoice","invoices",Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({ref}),
            fields=frozenset({"certification_status_l3","certification_date_l3"}),min_count=1,max_count=1),
        WritePermit("certify_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
            expected_attrs=(("entity_type",EntityType.INVOICE.value),("operation","update")),min_count=1,max_count=1),
        WritePermit("certify_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=frozenset({ref}),
            expected_attrs=(("entity_type","invoices"),),max_count=1))
    children=frozenset();sources=()
    if prepare_supplement_adjustment(db,scope.account_id,projected):
        linked=resolve_invoice_source_link(db,scope.account_id,inv.related_order_type,inv.related_order_id)
        children=frozenset({"PostInvoiceSupplement"});dates.add(journal_day(inv.issue_date_l1));sources=(("PostInvoiceSupplement",ref),("PostInvoiceSupplement",RowRef(linked.__tablename__,linked.id)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset(dates),permits,frozenset({EntityType.INVOICE.value}),source_refs=frozenset({ref}),
        children=children,required_children=children,required_child_counts=(("PostInvoiceSupplement",1),) if children else (),required_child_sources=sources)


def _read_cert(cmd,db,result,scope):
    inv=_invoice(db,scope,cmd.invoice_id)
    return (ResultProof(EntityType.INVOICE.value,RowRef("invoices",inv.id),scope,True,result.id==inv.id and
        inv.certification_status_l3==CertificationStatus.CERTIFIED and journal_day(inv.certification_date_l3)==journal_day(cmd.certification_date)),)


def _cert_prior(cmd,db,scope):return certify_replay(cmd,db) is not None


CERTIFY_INVOICE_IMPACT=ImpactDecl(_cert_plan,_read_cert,_observe_update,_cert_prior)
