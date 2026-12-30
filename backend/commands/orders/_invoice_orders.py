"""Canonical actual invoice source to order; no name-guessing or direct writes."""
from typing import Any,List
from decimal import Decimal, InvalidOperation
import models
from domain.purchase_purpose import resolve_inventory_account_code
from schemas.order import PurchaseItemCreate,SaleItemCreate
from errors import BusinessError,ErrorCode
from commands.base import dispatch


def resolve_invoice_partner(db,account_id,direction,name,confirmed=None,partner_id=None):
    model=models.Customer if direction=="out" else models.Supplier
    chosen=confirmed.get("partner_id") if confirmed is not None else partner_id
    if confirmed is not None and partner_id is not None and chosen!=partner_id:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"已确认业务和本次明确选择的往来方不同"})
    query=db.query(model).filter_by(account_id=account_id)
    if chosen:
        row=query.filter_by(id=chosen).one_or_none()
        if row is None:raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"明确选择的往来方不属于当前账本"})
        if confirmed is None and (row.name or "").strip()!=(name or "").strip():
            raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"所选实际往来方与票面交易对方不同，请核对真实业务关系"})
        return row
    matches=query.filter_by(name=(name or "").strip()).limit(2).all() if (name or "").strip() else []
    if len(matches)!=1:
        raise BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":"发票自动建单须明确选择同账真实往来方；重名或新客户/供应商请先选择或正式建档，不按名称猜"})
    return matches[0]


def _actual_date(business_date):
    if business_date is None:raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"business_date","field_label":"实际业务发生日期，不从开票日期猜"})
    return business_date


def _child_tax(invoice, confirmed):
    # Confirmed intake facts are persisted as JSON, so a decimal may be a string.
    # Convert the input exactly (no rounding/default), then the child's impact
    # contract still independently compares it with the flushed invoice row.
    raw=confirmed.get("tax_amount") if confirmed is not None else invoice.tax_amount_l1
    try:
        tax=Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise BusinessError(ErrorCode.VALIDATION_ERROR,
                            data={"details":"自动建单须明确有效的实际票面税额"}) from None
    if not tax.is_finite():
        raise BusinessError(ErrorCode.VALIDATION_ERROR,
                            data={"details":"自动建单须明确有效的实际票面税额"})
    return tax


def _auto_generate_sale_order(db:Any,account_id:int,operator:str,invoice:models.Invoice,items:List[dict],
                              business_date:Any=None,confirmed_business=None,partner_id=None):
    from ._order import CreateOrder
    customer=resolve_invoice_partner(db,account_id,"out",invoice.counterparty_name,confirmed_business,partner_id)
    order_items=[SaleItemCreate(**{k:it[k] for k in ("product_id","quantity","unit_price","tax_rate") if k in it}).to_orm_kwargs() for it in items]
    return dispatch(CreateOrder(account_id=account_id,operator=operator,order_type="sale",customer_id=customer.id,
        items=order_items,business_date=_actual_date(business_date),tax_amount=_child_tax(invoice,confirmed_business),
        has_invoice=True,notes=f"由发票 {invoice.invoice_no} 自动生成",auto_generated_from=invoice.invoice_no,
        source_invoice_id=invoice.id,deduct_inventory=True,payment_status="unpaid",payment_method="company"),db)


def _auto_generate_purchase_order(db:Any,account_id:int,operator:str,invoice:models.Invoice,items:List[dict],
    payment_method:str,business_date:Any=None,confirmed_business=None,purpose:str=None,partner_id=None):
    from ._order import CreateOrder
    supplier=resolve_invoice_partner(db,account_id,"in",invoice.counterparty_name,confirmed_business,partner_id)
    actual_purpose=confirmed_business["purpose"] if confirmed_business is not None else purpose
    if not actual_purpose:raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={"field":"purpose","field_label":"采购实际用途，材料/转售商品"})
    code=resolve_inventory_account_code(actual_purpose)
    lines=db.query(models.InvoiceItem).filter_by(invoice_id=invoice.id).order_by(models.InvoiceItem.id).all()
    order_items=[PurchaseItemCreate(product_id=i.product_id,quantity=i.quantity_l1,unit_price=i.unit_price_l1,tax_rate=i.tax_rate_l1,
        tax_amount=i.tax_amount_l1,amount_with_tax=i.amount_with_tax_l1).to_orm_kwargs() for i in lines]
    return dispatch(CreateOrder(account_id=account_id,operator=operator,order_type="purchase",supplier_id=supplier.id,
        items=order_items,business_date=_actual_date(business_date),tax_amount=_child_tax(invoice,confirmed_business),
        inventory_account_code=code,input_tax_deducted=confirmed_business["input_tax_deducted"] if confirmed_business else None,
        payment_method=payment_method,payment_status="unpaid",has_invoice=True,deduct_inventory=True,
        notes=f"由发票 {invoice.invoice_no} 自动生成",auto_generated_from=invoice.invoice_no,source_invoice_id=invoice.id),db)
