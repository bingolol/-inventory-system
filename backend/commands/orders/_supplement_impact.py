"""Actual purchase invoice supplement child: single source, one voucher and original product cost rows."""
from enums import AccountMoveState
import models
from models_finance import AccountMove
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole
from commands.impact_journal import journal_layout_permits, observe_journal_posting, journal_day as _day
from commands.impact_runtime import verify_gl_ownership
from services.purchase_invoice_supplement import prepare_supplement_adjustment,SOURCE_MODEL
from operation_result import EntityType
from errors import BusinessError,ErrorCode


def _bad(detail):return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":detail})


def _actual(db,scope,cmd):
    invoice=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=cmd.invoice_id).one_or_none()
    if invoice is None:raise _bad("当前账本实际补票发票未核")
    facts=prepare_supplement_adjustment(db,scope.account_id,invoice)
    if facts is None:raise _bad("本次实际补票没有新的价税分离事实，不重录")
    return invoice,*facts


def validate_supplement_child(cmd,db):
    from domain.pre_commit_scope import IMPACT_FRAME_KEY
    from commands.impact_runtime import actual_auth_scope
    from schemas.invoice import normalize_invoice_no,normalize_invoice_code
    frame=db.info.get(IMPACT_FRAME_KEY);parent=frame.parent if frame else None
    if parent is None or parent.plan.command_name not in ("CreateInvoice","UpdateInvoice","CertifyInvoice"):
        raise _bad("补票必须由正式建票/更新/认证父命令触发")
    invoice,*_=_actual(db,actual_auth_scope(db,cmd.account_id,write=False),cmd)
    p=parent.cmd
    if parent.plan.command_name=="CreateInvoice":
        if invoice.invoice_no!=normalize_invoice_no(p.invoice_no) or (invoice.invoice_code or "")!=(normalize_invoice_code(p.invoice_code) or ""):
            raise _bad("本次补票子命令与真实父发票不同")
    elif p.invoice_id!=invoice.id:raise _bad("本次补票子命令与真实父原票不同")


def supplement_day(cmd,db):
    invoice=db.query(models.Invoice).filter_by(account_id=cmd.account_id,id=cmd.invoice_id).one_or_none()
    if invoice is None:raise _bad("补票实际开票期间未核")
    return invoice.issue_date_l1


def _plan(cmd,db,scope):
    from ._impact import _settlement_permits
    from services.journal_layout import JournalLayoutBuilder
    from account_codes import ACCOUNTS_PAYABLE
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    invoice,order,product_amounts,payload,_=_actual(db,scope,cmd)
    day=_day(invoice.issue_date_l1);refs=frozenset({RowRef("invoices",invoice.id),RowRef("purchase_orders",order.id)})
    permits=[WritePermit("supplement_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_refs=refs,
            expected_attrs=(("entity_type",SOURCE_MODEL),("operation","create")),min_count=1,max_count=1)]
    for pid,amount in product_amounts.items():
        if not amount:continue
        product=db.query(models.Product).filter_by(account_id=scope.account_id,id=pid).one_or_none()
        inv=db.query(models.Inventory).filter_by(account_id=scope.account_id,product_id=pid).one_or_none()
        if product is None or inv is None:raise _bad("原补票商品及实际库存成本余额缺失")
        related=refs|frozenset({RowRef("products",pid)})
        permits.extend((
            WritePermit(f"supplement_stock_{pid}","stock_moves",Operation.INSERT,WriteRole.FACT,relation_refs=related,
              expected_attrs=(("source_type",SOURCE_MODEL),("quantity_l1",0),("total_cost_l2",-amount)),min_count=1,max_count=1),
            WritePermit(f"supplement_inventory_{pid}","inventory",Operation.UPDATE,WriteRole.DERIVED,
              row_refs=frozenset({RowRef("inventory",inv.id)}),relation_refs=related,
              fields=frozenset({"total_value_l4","average_cost_l4","last_updated"}),min_count=1,max_count=1)))
    permits.extend(journal_layout_permits(db,scope,day,financial_type=EntityType.PURCHASE_INVOICE_SUPPLEMENT,
        source_type=SOURCE_MODEL,source_slot="invoice",source_payload=payload))
    if payload["payable_adjustment"]:
        ap=JournalLayoutBuilder(db).account_id(scope.gl_ledger_id,ACCOUNTS_PAYABLE)
        permits.extend(_settlement_permits(db,scope,order.supplier_id,False,ap,
            linked_keys={(EntityType.PURCHASE_ORDER.value,order.id)},is_debit=payload["payable_adjustment"]<0))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset({EntityType.INVOICE.value,"order","voucher"}),source_refs=refs)


def _read(cmd,db,result,scope):
    invoice=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=cmd.invoice_id).one_or_none()
    order=db.query(models.PurchaseOrder).filter_by(account_id=scope.account_id,id=invoice.related_order_id).one_or_none() if invoice else None
    if order is None:raise _bad("补票实际原采购关系未核")
    rows=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE_MODEL,source_id=invoice.id,state=AccountMoveState.POSTED,
                                        is_reversal=False,purchase_order_ref=order.id).all()
    if len(rows)!=1:raise _bad("实际补票凭证未唯一核实")
    return (ResultProof(EntityType.INVOICE.value,RowRef("invoices",invoice.id),scope,True,result["invoice_id"]==invoice.id),
            ResultProof("order",RowRef("purchase_orders",order.id),scope,True,result["purchase_order_id"]==order.id),
            ResultProof("voucher",RowRef("account_moves",rows[0].id),scope,True,rows[0].id==result["move_id"] and rows[0].date_l1==_day(invoice.issue_date_l1)))


def _observe(db,records,scope):
    from ._impact import _observed_settlement
    own={"stock_moves","inventory","operation_logs"}
    journal=[r for r in records if r["table"] not in own and r["table"]!="account_partial_reconciles" and
             not(r["table"]=="account_move_lines" and r["operation"]=="update")]
    moves=[db.get(AccountMove,r["row_id"]) for r in journal if r["table"]=="account_moves" and r["operation"]=="insert"]
    if len(moves)!=1:return (),(ImpactViolation("UNOBSERVED_WRITE","account_moves"),)
    move=moves[0];invoice=db.query(models.Invoice).filter_by(account_id=scope.account_id,id=move.source_id).one_or_none()
    order=db.query(models.PurchaseOrder).filter_by(account_id=scope.account_id,id=invoice.related_order_id).one_or_none() if invoice else None
    if invoice is None or order is None or move.purchase_order_ref!=order.id:
        return (),(ImpactViolation("WRONG_LEDGER_OR_IDENTITY","account_moves"),)
    day=_day(invoice.issue_date_l1);refs={RowRef("invoices",invoice.id),RowRef("purchase_orders",order.id)}
    writes,errors=observe_journal_posting(db,journal,scope,source_models={SOURCE_MODEL:(models.Invoice,"invoices")},audit_targets={})
    writes,errors=list(writes),list(errors)
    observed,failures=_observed_settlement(db,records,scope,move);writes.extend(observed);errors.extend(failures)
    actual_products={i.product_id for i in order.items}
    stocks={s.product_id for s in db.query(models.StockMove).filter_by(account_id=scope.account_id,source_type=SOURCE_MODEL,source_id=invoice.id)}
    for r in records:
        t,i,op=r["table"],r["row_id"],r["operation"]
        if t not in own:continue
        facts=r["after"];row=RowRef(t,i);related=set(refs);dates=frozenset({day});attrs=()
        if facts.get("account_id")!=scope.account_id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",t,row));continue
        if t in ("stock_moves","inventory"):
            pid=facts.get("product_id");p=db.get(models.Product,pid)
            if p is None or p.account_id!=scope.account_id or pid not in actual_products or pid not in stocks:
                errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
            related.add(RowRef("products",pid));role=WriteRole.DERIVED if t=="inventory" else WriteRole.FACT
            if t=="stock_moves":
                if facts.get("source_type")!=SOURCE_MODEL or facts.get("source_id")!=invoice.id:
                    errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
                dates=frozenset({_day(facts["move_date_l1"])})
                attrs=tuple((k,facts.get(k)) for k in ("source_type","quantity_l1","total_cost_l2"))
        elif t=="operation_logs" and facts.get("entity_type")==SOURCE_MODEL and facts.get("entity_id")==invoice.id:
            role=WriteRole.AUDIT;dates=frozenset();attrs=(("entity_type",SOURCE_MODEL),("operation",facts.get("operation")))
        else:errors.append(ImpactViolation("UNOBSERVED_WRITE",t,row));continue
        writes.append(ObservedWrite(t,row,Operation(op),role,scope,dates,r["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


SUPPLEMENT_IMPACT=ImpactDecl(_plan,_read,_observe)
