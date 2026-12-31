"""供应商 + 客户 读取 CRUD

写操作已迁移至 commands 层（CreatePartner/UpdatePartner/DeletePartner）。
本模块仅读取往来方及其历史引用。
"""

from sqlalchemy.orm import Session
import models
from utils import get_or_404
from errors import BusinessError, ErrorCode


# ── 供应商 ──

def list_suppliers(db: Session, account_id: int, skip: int = 0, limit: int = 100, search: str = None):
    q = db.query(models.Supplier).filter(models.Supplier.account_id == account_id)
    if search:
        q = q.filter(models.Supplier.name.contains(search))
    total = q.count()
    items = q.order_by(models.Supplier.id.asc()).offset(skip).limit(limit).all()
    return total, items


def get_supplier(db: Session, account_id: int, supplier_id: int):
    return get_or_404(db, models.Supplier, supplier_id, account_id)


# ── 客户 ──

def list_customers(db: Session, account_id: int, skip: int = 0, limit: int = 100, search: str = None):
    q = db.query(models.Customer).filter(models.Customer.account_id == account_id)
    if search:
        q = q.filter(models.Customer.name.contains(search))
    total = q.count()
    items = q.order_by(models.Customer.id.asc()).offset(skip).limit(limit).all()
    return total, items


def get_customer(db: Session, account_id: int, customer_id: int):
    return get_or_404(db, models.Customer, customer_id, account_id)


def has_partner_history(db: Session, partner_type: str, partner_id: int) -> bool:
    """即使往来余额为零，退货、凭证和遗留历史记录也须保留原往来方。"""
    from models_finance import AccountMoveLine, BadDebt, SaleReturn, PurchaseReturn, PurchaseEstimate

    if partner_type == "customer":
        sources = [(models.SaleOrder, "customer_id"), (SaleReturn, "customer_id")]
    elif partner_type == "supplier":
        sources = [(models.PurchaseOrder, "supplier_id"), (PurchaseReturn, "supplier_id"),
                   (PurchaseEstimate, "supplier_id")]
    else:
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "未知往来方类型"})
    for model, key in sources:
        if db.query(model.id).filter(getattr(model, key) == partner_id).first() is not None:
            return True
    return any(
        db.query(model.id).filter_by(partner_type=partner_type, partner_id=partner_id).first() is not None
        for model in (AccountMoveLine, BadDebt)
    )
