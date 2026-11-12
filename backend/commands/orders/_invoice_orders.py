"""发票自动生单 — 从 _invoice.py 拆分出来的独立模块

职责：根据进项/销项发票自动生成采购单/销售单。
避免 _invoice.py 同时承载"发票命令"与"订单生成"两种职责。
"""

from typing import Any, List

import models
from domain.purchase_purpose import resolve_inventory_account_code
from schemas.order import PurchaseItemCreate, SaleItemCreate

from ._lifecycle import OrderLifecycle


def _auto_generate_sale_order(db: Any, account_id: int, operator: str,
                              invoice: models.Invoice, items: List[dict],
                              business_date: Any = None, confirmed_business=None) -> models.SaleOrder:
    """根据销项发票自动生成销售单。

    business_date 为确认后的实际销售日期；未提供时沿用开票日期（既有行为）。
    """
    # 客户按名称复用/新建：UI 侧（销售单/销售发票）在提交前已走重名确认（P2），
    # 这里保留按名称兜底，供无 UI 的接口调用与历史导入使用，不再额外弹确认。
    customer = db.query(models.Customer).filter(
        models.Customer.account_id == account_id,
        models.Customer.name == invoice.counterparty_name,
    ).first()
    if not customer and invoice.counterparty_name:
        customer = models.Customer(
            account_id=account_id, name=invoice.counterparty_name,
            contact="", phone="",
        )
        db.add(customer)
        db.flush()
    customer_id = customer.id if customer else None
    if confirmed_business is not None:
        customer_id = confirmed_business['partner_id']
    order_items = [
        SaleItemCreate(**{k: it[k] for k in ('product_id', 'quantity', 'unit_price', 'tax_rate') if k in it})
        .to_orm_kwargs()
        for it in items
    ]
    return OrderLifecycle.create_sale_order(
        db=db, account_id=account_id, operator=operator,
        items=order_items, sale_date=business_date or invoice.issue_date_l1,
        customer_id=customer_id,
        tax_amount=confirmed_business['tax_amount'] if confirmed_business else invoice.tax_amount_l1,
        has_invoice=True,
        notes=f"由发票 {invoice.invoice_no} 自动生成",
        auto_generated_from=invoice.invoice_no,
    )


def _auto_generate_purchase_order(db: Any, account_id: int, operator: str,
                                  invoice: models.Invoice, items: List[dict],
                                  payment_method: str = "company",
                                  business_date: Any = None, confirmed_business=None,
                                  purpose: str = None) -> models.PurchaseOrder:
    """根据进项发票自动生成采购单。

    payment_method: company（公司采购，贷 2202）或 private_advance（个人垫付，贷 2241）。
    business_date 为确认后的实际采购日期；未提供时沿用开票日期（既有行为）。
    purpose: 用户确认的采购用途（materials→1403、resale→1405）；收件事实优先。
    """
    supplier_id = None
    supplier = db.query(models.Supplier).filter(
        models.Supplier.account_id == account_id,
        models.Supplier.name == invoice.counterparty_name,
    ).first()
    if supplier:
        supplier_id = supplier.id
    if confirmed_business is not None:
        supplier_id = confirmed_business['partner_id']
    inventory_account_code = resolve_inventory_account_code(
        confirmed_business['purpose'] if confirmed_business is not None else purpose
    )
    invoice_items = db.query(models.InvoiceItem).filter(
        models.InvoiceItem.invoice_id == invoice.id,
    ).order_by(models.InvoiceItem.id).all()
    order_items = [
        PurchaseItemCreate(
            product_id=item.product_id,
            quantity=item.quantity_l1,
            unit_price=item.unit_price_l1,
            tax_rate=item.tax_rate_l1,
            tax_amount=item.tax_amount_l1,
            amount_with_tax=item.amount_with_tax_l1,
        ).to_orm_kwargs()
        for item in invoice_items
    ]
    return OrderLifecycle.create_purchase_order(
        db=db, account_id=account_id, operator=operator,
        items=order_items, purchase_date=business_date or invoice.issue_date_l1,
        supplier_id=supplier_id,
        tax_amount=confirmed_business['tax_amount'] if confirmed_business else invoice.tax_amount_l1,
        inventory_account_code=inventory_account_code,
        input_tax_deducted=confirmed_business['input_tax_deducted'] if confirmed_business else None,
        payment_method=payment_method,
        notes=f"由发票 {invoice.invoice_no} 自动生成",
        auto_generated_from=invoice.invoice_no,
    )
