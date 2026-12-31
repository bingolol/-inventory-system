"""Actual invoice-driven order: one source, one child, no alternate posting path."""
from types import SimpleNamespace
import models
from commands.impact_bank import _day,_journal_scope_permits,_bank_journal_permits
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,Operation,ResultProof,RowRef,WritePermit,WriteRole
from commands.impact_runtime import verify_gl_ownership
from errors import BusinessError,ErrorCode
from enums import OrderStatus,PaymentMethod
from operation_result import EntityType


def _invalid(msg):return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":msg})


def _actual_invoice(cmd,db,*,parent=True):
    from schemas.invoice import normalize_invoice_no,normalize_invoice_code
    sale=cmd.order_type=="sale"
    if cmd.order_type not in ("sale","purchase") or not cmd.source_invoice_id or not cmd.business_date or not cmd.has_invoice:
        raise _invalid("只允许同账真实原蓝票、已确认实际业务日驱动创建订单")
    # The parent has flushed its actual invoice rows in this same transaction.
    # ORM instances may still carry JSON strings from assignment; refreshing
    # hydrates Numeric columns from SQLite (Decimal), not the parent request.
    invoice=db.query(models.Invoice).filter_by(account_id=cmd.account_id,id=cmd.source_invoice_id,
        invoice_no=cmd.auto_generated_from,direction="out" if sale else "in",is_red_invoice=False,is_reversed=False).populate_existing().one_or_none()
    if invoice is None:raise _invalid("指定原票身份/方向/账套未核实")
    if parent:
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame and frame.plan.command_name=="CreateOrder":frame=frame.parent
        if not frame or frame.plan.command_name!="CreateInvoice":
            raise _invalid("不能用原票号字符串或裸发票ID创建订单，必须由实际建票命令派发")
        p=frame.cmd
        if (p.is_red_invoice or invoice.invoice_no!=normalize_invoice_no(p.invoice_no)
                or (invoice.invoice_code or "")!=(normalize_invoice_code(p.invoice_code) or "")
                or (p.sale_order_action if sale else p.purchase_order_action)!="auto_create"
                or _day(p.business_date)!=_day(cmd.business_date)
                or invoice.related_order_id is not None):
            raise _invalid("真实父确认的原票、方向、业务日期或建单动作不匹配")
        from ._invoice_orders import resolve_invoice_partner
        actual=resolve_invoice_partner(db,cmd.account_id,invoice.direction,invoice.counterparty_name,p.confirmed_business,p.partner_id)
        if actual.id!=(cmd.customer_id if sale else cmd.supplier_id):
            raise _invalid("实际子订单往来方与已确认父票不一致")
    model=models.SaleOrder if sale else models.PurchaseOrder
    if parent and db.query(model.id).filter_by(account_id=cmd.account_id,source_invoice_id=invoice.id).first():
        raise _invalid("该真实源发票已生成一张原单，不重建")
    lines=db.query(models.InvoiceItem).filter_by(invoice_id=invoice.id).order_by(models.InvoiceItem.id).populate_existing().all()
    facts={i.product_id:(i.quantity_l1,i.unit_price_l1,i.tax_rate_l1) for i in lines}
    incoming={i["product_id"]:(i["quantity_l1"],i["unit_price_l1"],i["tax_rate_l1"]) for i in cmd.items}
    if not lines or len(lines)!=len(facts) or len(cmd.items)!=len(incoming) or facts!=incoming or cmd.tax_amount!=invoice.tax_amount_l1:
        raise _invalid("子订单实际商品/数量/价格/税额与原票不一致")
    if not sale and any((i["tax_amount_l1"],i["amount_with_tax_l1"]) !=
        (next(x for x in lines if x.product_id==i["product_id"]).tax_amount_l1,
         next(x for x in lines if x.product_id==i["product_id"]).amount_with_tax_l1) for i in cmd.items):
        raise _invalid("采购子单行税额和含税实际源不一致")
    if cmd.payment_status!="unpaid" or cmd.deduct_inventory is not True:
        raise _invalid("发票自动建单不得凭空结清或跳过实际库存")
    return sale,invoice,model,lines


def validate_invoice_order(cmd,db):_actual_invoice(cmd,db)


def _plan(cmd,db,scope):
    from account_codes import (ACCOUNTS_RECEIVABLE,ACCOUNTS_PAYABLE,MAIN_BUSINESS_INCOME,MAIN_BUSINESS_COST,INVENTORY_GOODS,VAT_OUTPUT,VAT_SMALL_SCALE)
    from engine_finance import FinanceEngine
    from engine_inventory import InventoryEngine
    from engine_journal import JournalEngine
    from policy.business_date import is_future_business_date
    from ._impact import _document_permit,_partner_ref,_settlement_permits
    from ._lifecycle import OrderLifecycle
    sale,invoice,model,lines=_actual_invoice(cmd,db)
    day=_day(cmd.business_date);invoice_ref=RowRef("invoices",invoice.id);table=model.__tablename__
    item_table="sale_items" if sale else "purchase_items";kind=EntityType.SALE_ORDER if sale else EntityType.PURCHASE_ORDER
    partner=cmd.customer_id if sale else cmd.supplier_id
    intake=OrderLifecycle._sale_intake if sale else OrderLifecycle._purchase_intake
    if not sale and not cmd.inventory_account_code:
        raise _invalid("采购必须明确用途和对应库存科目")
    intake.validate_lines(db, scope.account_id, cmd.items,
                          INVENTORY_GOODS if sale else cmd.inventory_account_code)
    permits=[
        WritePermit("order",table,Operation.INSERT,WriteRole.FACT,result_slot="order",relation_refs=_partner_ref(partner,sale)|frozenset({invoice_ref}),
            expected_attrs=(("source_type",EntityType.INVOICE.value),("partner_id",partner)),min_count=1,max_count=1),
        WritePermit("order_final",table,Operation.UPDATE,WriteRole.FACT,row_slot="order",
            fields=frozenset({"total_price_l1","tax_amount_l1","status","auto_generated_from","source_invoice_id"}),min_count=1,max_count=3),
        _document_permit(db,scope,day,sale),
        WritePermit("order_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("order",),
            expected_attrs=(("entity_type",kind.value),("operation","create")),min_count=1,max_count=1),
        WritePermit("order_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("order",),
            expected_attrs=(("entity_type",table),),max_count=3)]
    suspended=is_future_business_date(day);engine=InventoryEngine(db);cost_positive=False
    for item in lines:
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=item.product_id).one_or_none()
        if product is None:raise _invalid("原票商品不属于当前账套")
        pref=RowRef("products",product.id)
        permits.append(WritePermit(f"item_{product.id}",item_table,Operation.INSERT,WriteRole.FACT,
            relation_refs=frozenset({pref}),relation_slots=("order",),expected_attrs=(("quantity_l1",item.quantity_l1),),min_count=1,max_count=1))
        if suspended:continue
        if sale:
            permits.append(WritePermit(f"item_cost_{product.id}",item_table,Operation.UPDATE,WriteRole.DERIVED,
                relation_refs=frozenset({pref}),relation_slots=("order",),fields=frozenset({"unit_cost_l2"}),max_count=1))
        if not product.track_inventory_l3:continue
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=product.id).one_or_none()
        if sale:
            _,_,_,cost,_,_,_=engine.prepare_outbound_cost(scope.account_id,product,item.quantity_l1);cost_positive|=cost>0
        if inv is None:
            permits.append(WritePermit(f"cache_insert_{product.id}","inventory",Operation.INSERT,WriteRole.DERIVED,
                relation_refs=frozenset({pref}),relation_slots=("order",),min_count=1,max_count=1))
        permits.extend((
            WritePermit(f"inventory_{product.id}","inventory",Operation.UPDATE,WriteRole.DERIVED,
                row_refs=frozenset({RowRef("inventory",inv.id)}) if inv else frozenset(),relation_refs=frozenset({pref}),
                relation_slots=("order",),fields=frozenset({"quantity_l4","average_cost_l4","total_value_l4","last_updated"}),min_count=1,max_count=1),
            WritePermit(f"stock_{product.id}","stock_moves",Operation.INSERT,WriteRole.FACT,relation_refs=frozenset({pref}),
                relation_slots=("order",),expected_attrs=(("source_type",kind.value),("quantity_l1",-item.quantity_l1 if sale else item.quantity_l1)),
                min_count=1,max_count=1)))
    slots={"order"}
    if not suspended:
        verify_gl_ownership(db,scope,scope.gl_ledger_id);journal=JournalEngine(db);finance=FinanceEngine(db,scope.account_id)
        if sale:
            config=finance._account_config(day);tax=VAT_SMALL_SCALE if config["taxpayer_type"]=="small_scale" else VAT_OUTPUT
            codes=[ACCOUNTS_RECEIVABLE,MAIN_BUSINESS_INCOME,tax]
            if cost_positive:codes.extend((MAIN_BUSINESS_COST,INVENTORY_GOODS))
            ids=[journal._get_leaf_account_id(scope.gl_ledger_id,c) for c in codes]
            layout=tuple((i,partner or 0,EntityType.CUSTOMER.value) if c==ACCOUNTS_RECEIVABLE else (i,None,None) for c,i in zip(codes,ids))
            permits.extend(_journal_scope_permits(db,scope,day,kind,"SALE",ids,source_type=kind.value,source_slot="order",line_layout=layout))
            permits.extend(_settlement_permits(db,scope,partner,True,ids[0]))
        else:
            # Source is the already persisted, typed invoice rows; reuse the
            # actual purchase payload builder without creating a provisional ORM row.
            temporary=SimpleNamespace(id=None,supplier_id=partner,source_invoice_id=invoice.id,auto_generated_from=invoice.invoice_no,
                source_type=EntityType.INVOICE.value,purchase_date_l1=day,payment_method=cmd.payment_method,inventory_account_code_l3=cmd.inventory_account_code,
                input_tax_deducted_l1=cmd.input_tax_deducted,total_price_l1=invoice.amount_with_tax_l1,
                tax_amount_l1=invoice.tax_amount_l1,items=lines)
            payload=finance.purchase_journal_source(temporary)
            permits.extend(_bank_journal_permits(db,scope,day,financial_type=kind,source_type=kind.value,source_slot="order",source_payload=payload))
            if cmd.payment_method!=PaymentMethod.PRIVATE_ADVANCE:
                ap=journal._get_leaf_account_id(scope.gl_ledger_id,ACCOUNTS_PAYABLE)
                permits.extend(_settlement_permits(db,scope,partner,False,ap))
        slots.add("voucher")
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),
        frozenset(slots),source_refs=frozenset({invoice_ref}))


def _read(cmd,db,result,scope):
    from models_finance import AccountMove
    sale,invoice,model,lines=_actual_invoice(cmd,db,parent=False)
    order=db.query(model).filter_by(account_id=scope.account_id,id=result.id,source_invoice_id=invoice.id).populate_existing().one_or_none()
    if order is None:raise _invalid("真实子原单/源原票未核实")
    item_model=models.SaleItem if sale else models.PurchaseItem
    actual_lines=db.query(item_model).filter_by(order_id=order.id).populate_existing().all()
    def line_facts(line):
        core=(line.quantity_l1,line.unit_price_l1,line.tax_rate_l1,line.total_price_l1)
        return core if sale else core+(line.tax_amount_l1,line.amount_with_tax_l1)
    expected={i.product_id:line_facts(i) for i in lines}
    actual={i.product_id:line_facts(i) for i in actual_lines}
    exact=(len(lines)==len(actual_lines)==len(expected)==len(actual) and expected==actual
           and order.tax_amount_l1==invoice.tax_amount_l1 and order.total_price_l1==invoice.amount_with_tax_l1
           and order.auto_generated_from==invoice.invoice_no and _day(order.sale_date_l1 if sale else order.purchase_date_l1)==_day(cmd.business_date)
           and (order.customer_id if sale else order.supplier_id)==(cmd.customer_id if sale else cmd.supplier_id))
    proofs=[ResultProof("order",RowRef(order.__tablename__,order.id),scope,True,exact)]
    if order.status!=OrderStatus.SUSPENDED:
        moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value,
                                            source_id=order.id,is_reversal=False,state="posted").all()
        if len(moves)!=1:raise _invalid("初始发票订单凭证不唯一")
        proofs.append(ResultProof("voucher",RowRef("account_moves",moves[0].id),scope,True,moves[0].date_l1==_day(cmd.business_date)))
    return tuple(proofs)


def _observe(db,records,scope):
    from ._impact import _observe_order
    tables={r["table"] for r in records if r["table"] in ("sale_orders","purchase_orders")}
    if len(tables)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE",detail="不能唯一核实发票子订单"),)
    return _observe_order(db,records,scope,next(iter(tables))=="sale_orders")


INVOICE_ORDER_IMPACT=ImpactDecl(_plan,_read,_observe)
