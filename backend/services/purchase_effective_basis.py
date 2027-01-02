"""Actual original purchase and certified supplemental valuation source chain.

This is source evidence, not a new allocation or tax calculator. It reads the
original posted GL, real related supplementary voucher, same-product immutable
stock facts and actual invoice lines. Unknown history is a blocker, never a
current status/purchase-price guess.
"""
from enums import AccountMoveState, InvoiceDirection
from utils.price import ROUND_HALF_UP, zero_if_absent
from operation_result import EntityType
from collections import defaultdict
from decimal import Decimal
import models
from account_codes import ACCOUNTS_PAYABLE,ADMINISTRATIVE_EXPENSES,VAT_INPUT
from errors import BusinessError,ErrorCode
from models_finance import AccountMove,LedgerAccount
from policy.business_date import as_business_date
from utils import Q2


def _bad(details):
    return BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"original_purchase_basis",
        "field_label":"实际已过账原采购及认证补票成本链","details":details})


def _original_invoice(db,account,order):
    qry=db.query(models.Invoice).filter_by(account_id=account,related_order_type=EntityType.PURCHASE_ORDER.value,related_order_id=order.id,
                                          direction=InvoiceDirection.IN,is_red_invoice=False)
    if order.source_invoice_id is not None:
        return qry.filter_by(id=order.source_invoice_id).one_or_none()
    if order.auto_generated_from:
        rows=qry.filter_by(invoice_no=order.auto_generated_from).all()
        if len(rows)!=1:raise _bad("旧发票驱动采购原发票逆关联不唯一")
        return rows[0]
    if order.source_type!="no_invoice":
        rows=qry.all()
        if len(rows)!=1:raise _bad("旧采购原始发票唯一逆关联缺证")
        return rows[0]
    return None


def _active_supplement(db,account,ledger,order,cutoff):
    invoice_ids=[r[0] for r in db.query(models.Invoice.id).filter_by(account_id=account,
                related_order_type=EntityType.PURCHASE_ORDER.value,related_order_id=order.id,direction=InvoiceDirection.IN,is_red_invoice=False)]
    from sqlalchemy import or_
    query=db.query(AccountMove).filter(AccountMove.ledger_id==ledger,AccountMove.source_type==EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,
        AccountMove.state=="posted",AccountMove.is_reversal==False,
        or_(AccountMove.purchase_order_ref==order.id,AccountMove.source_id.in_(invoice_ids)))
    if cutoff is not None:query=query.filter(AccountMove.date_l1<=cutoff)
    active=[]
    for move in query.all():
        if move.source_id not in invoice_ids or move.purchase_order_ref not in (None,order.id):
            raise _bad("补票实际原采购关联与凭证引用冲突")
        reversals=db.query(AccountMove).filter_by(reversed_entry_id=move.id,state=AccountMoveState.POSTED,is_reversal=True)
        if cutoff is not None:reversals=reversals.filter(AccountMove.date_l1<=cutoff)
        rows=reversals.all()
        if len(rows)>1 or any(r.ledger_id!=ledger for r in rows):raise _bad("补票原凭证反向归属不明")
        if not rows:active.append(move)
    if len(active)>1:raise _bad("同一原采购多个实际生效补票凭证")
    return active[0] if active else None


def effective_purchase_basis(db,account,order,*,as_of=None):
    from services.general_ledger_identity import get_existing_ledger_id
    from services.purchase_original_source import resolve_original_purchase_accounts
    from accounting_engine import AccountingEngine
    from domain.line_tax import resolve_line_tax
    cutoff=as_business_date(as_of) if as_of is not None else None
    ledger=get_existing_ledger_id(db,account)
    if ledger is None or order.account_id!=account:raise _bad("原采购永久账套归属不明")
    liability,partner,partner_type,original_debits=resolve_original_purchase_accounts(db,account,order.id,as_of=cutoff)
    original_vat=original_debits.get(VAT_INPUT,Decimal(0))
    supplement=_active_supplement(db,account,ledger,order,cutoff)
    changes=defaultdict(lambda:Decimal(0));product_changes={};tax_invoice=_original_invoice(db,account,order) if original_vat else None
    if supplement is not None:
        invoice=db.query(models.Invoice).filter_by(account_id=account,id=supplement.source_id,
            related_order_type=EntityType.PURCHASE_ORDER.value,related_order_id=order.id,direction=InvoiceDirection.IN,is_red_invoice=False).one_or_none()
        if (invoice is None or invoice.invoice_type!="special" or invoice.certification_status_l3!="certified" or
            invoice.certification_date_l3 is None or (cutoff is not None and as_business_date(invoice.certification_date_l3)>cutoff)):
            raise _bad("已过账补票与实际认证证据/截止日不一致")
        for line in supplement.line_ids:
            acc=db.query(LedgerAccount).filter_by(id=line.ledger_account_id,ledger_id=ledger).one_or_none()
            if acc is None or acc.code not in (VAT_INPUT,ACCOUNTS_PAYABLE,order.inventory_account_code_l3,ADMINISTRATIVE_EXPENSES):
                raise _bad("补票凭证包含无法证实的成本/税额/付款责任科目")
            if acc.code==ACCOUNTS_PAYABLE and (liability!=ACCOUNTS_PAYABLE or line.partner_id!=partner or line.partner_type!=partner_type):
                raise _bad("补票应付差额没有实际原供应商责任证据")
            if line.debit_l2 is None and line.credit_l2 is None:
                raise _bad("补票凭证分录借贷金额均缺失，无法确认成本和税额")
            changes[acc.code] += zero_if_absent(line.debit_l2) - zero_if_absent(line.credit_l2)
        if changes[VAT_INPUT]<0 or (original_vat and changes[VAT_INPUT]>0):
            raise _bad("原采购和补票实际进项重复或方向冲突")
        if changes[VAT_INPUT]>0:tax_invoice=invoice
        rows=db.query(models.StockMove).filter_by(account_id=account,source_type=EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,source_id=invoice.id).all()
        allowed={i.product_id for i in order.items}
        for row in rows:
            product=db.query(models.Product).filter_by(account_id=account,id=row.product_id).one_or_none()
            if (row.product_id in product_changes or row.product_id not in allowed or product is None or not product.track_inventory_l3
                    or row.quantity_l1!=0 or row.total_cost_l2 is None or row.move_date_l1 is None
                    or as_business_date(row.move_date_l1)!=supplement.date_l1):raise _bad("补票实际库存价值来源不唯一或商品/日期不一致")
            product_changes[row.product_id]=row.total_cost_l2
        if sum(product_changes.values(),Decimal(0))!=changes[order.inventory_account_code_l3]:
            raise _bad("补票实际库存价值流水与原存货科目分录不一致")
    vat_amount=original_vat+changes[VAT_INPUT]
    if vat_amount<0 or (vat_amount and (tax_invoice is None or tax_invoice.tax_amount_l1!=vat_amount)):
        raise _bad("原采购及补票实际进项税额与源发票不一致")
    if vat_amount and (tax_invoice.certification_status_l3!="certified" or tax_invoice.certification_date_l3 is None or
            (cutoff is not None and as_business_date(tax_invoice.certification_date_l3)>cutoff)):
        raise _bad("当前记账截止日实际认证证据缺失")
    lines={};taxes={};original_groups=defaultdict(lambda:Decimal(0));effective_groups=defaultdict(lambda:Decimal(0));service_items=[]
    for item in order.items:
        product=db.query(models.Product).filter_by(account_id=account,id=item.product_id).one_or_none()
        if product is None:raise _bad("原采购商品不属于当前账套")
        stock=db.query(models.StockMove).filter_by(account_id=account,source_type=EntityType.PURCHASE_ORDER.value,source_id=order.id,
                                                   product_id=product.id).all()
        if product.track_inventory_l3:
            if len(stock)!=1 or stock[0].quantity_l1!=item.quantity_l1 or stock[0].total_cost_l2 is None:
                raise _bad("实际原采购库存流水数量、价值或唯一性不一致")
            base=stock[0].total_cost_l2;code=order.inventory_account_code_l3
        else:
            if product.track_inventory_l3 is not False or stock:raise _bad("原服务商品分类或实际库存流水冲突")
            base=AccountingEngine().purchase_original_line_cost(movement_cost=None,movement_present=False,line_net=item.total_price_l1,
                line_gross=item.amount_with_tax_l1,header_gross=order.total_price_l1,line_count=len(order.items),
                enable_vat_deduction=bool(original_vat),product_id=product.id)
            code=ADMINISTRATIVE_EXPENSES;service_items.append(product.id)
        if base is None:raise _bad("原商品成本缺值")
        if product.id in lines:raise _bad("原采购商品行非唯一")
        original_groups[code]+=base
        value=base+product_changes.get(product.id,Decimal(0));lines[product.id]={"cost":value,"account_code":code,"stock":stock[0] if stock else None}
        effective_groups[code]+=value
        if vat_amount:
            candidates=db.query(models.InvoiceItem).filter_by(invoice_id=tax_invoice.id,product_id=product.id).all()
            if len(candidates)>1 or candidates and candidates[0].quantity_l1!=item.quantity_l1:
                raise _bad("实际认证票行与原采购商品/数量不唯一")
            if not candidates and len(order.items)>1:
                raise _bad("实际认证票缺逐商品税额来源，不能人工猜分摊")
            raw=candidates[0].tax_amount_l1 if candidates else None
            taxes[product.id]=abs(resolve_line_tax(raw,line_count=len(order.items),header_tax=vat_amount,
                missing_code=ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED,missing_data={"field":"tax_invoice_item","product_id":product.id}))
        else:taxes[product.id]=Decimal(0)
    if changes[ADMINISTRATIVE_EXPENSES]:
        if len(service_items)!=1:raise _bad("补票服务成本缺实际逐行分摊；不能按金额猜服务归属")
        lines[service_items[0]]["cost"]+=changes[ADMINISTRATIVE_EXPENSES]
        effective_groups[ADMINISTRATIVE_EXPENSES]+=changes[ADMINISTRATIVE_EXPENSES]
    codes=set(original_groups)|set(effective_groups)
    if any(original_groups[c].quantize(Q2, rounding=ROUND_HALF_UP)!=original_debits.get(c,Decimal(0)) for c in codes):
        raise _bad("原采购逐商品实际成本与原凭证成本科目不一致")
    if any(effective_groups[c].quantize(Q2, rounding=ROUND_HALF_UP)!=(original_debits.get(c,Decimal(0))+changes[c]).quantize(Q2, rounding=ROUND_HALF_UP) for c in codes):
        raise _bad("实际补票后商品成本与原/补价税凭证不一致")
    if any(v["cost"]<0 for v in lines.values()) or sum(taxes.values(),Decimal(0))!=vat_amount:
        raise _bad("补票后成本或实际进项逐行税额不守恒")
    effective_debits={**original_debits,**{c:effective_groups[c] for c in codes},VAT_INPUT:vat_amount}
    return {"liability":liability,"partner":partner,"partner_type":partner_type,"debits":effective_debits,
            "vat":bool(vat_amount),"tax_invoice":tax_invoice,"supplement":supplement,
            "lines":{pid:{**value,"tax":taxes[pid]} for pid,value in lines.items()}}
