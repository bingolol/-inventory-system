"""资料收件查询（只读）"""

from typing import Optional, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

from models import InvoiceIntake, PurchaseOrder, SaleOrder
from operation_result import EntityType
from utils import normalize_business_key


def matching_numbers(db: Session, account_id: int, normalized_no: str):
    """收件保留原文，只取本账本编号列，按正式票号规则比对。"""
    rows = db.query(InvoiceIntake.id, InvoiceIntake.invoice_no, InvoiceIntake.invoice_id).filter(
        InvoiceIntake.account_id == account_id, InvoiceIntake.invoice_no.isnot(None)).order_by(InvoiceIntake.id)
    return [r for r in rows if normalize_business_key(r.invoice_no) == normalized_no]


def invoice_order_status(db: Session, invoice) -> Optional[str]:
    """从发票关联的实际订单读取状态，保存发票不能证明已过账。"""
    model = {EntityType.PURCHASE_ORDER.value: PurchaseOrder,
             EntityType.SALE_ORDER.value: SaleOrder}.get(invoice.related_order_type)
    if model is None:
        return None
    return db.query(model.status).filter(model.account_id == invoice.account_id,
                                         model.id == invoice.related_order_id).scalar()


def find_by_file_sha(db: Session, account_id: int, file_sha256: str) -> Optional[InvoiceIntake]:
    """按原件指纹查同一账本内的收件"""
    return db.query(InvoiceIntake).filter(
        InvoiceIntake.account_id == account_id,
        InvoiceIntake.file_sha256 == file_sha256,
    ).first()


def get_intake(db: Session, account_id: int, intake_id: int) -> Optional[InvoiceIntake]:
    """按账本和收件ID查询"""
    return db.query(InvoiceIntake).filter(
        InvoiceIntake.id == intake_id,
        InvoiceIntake.account_id == account_id,
    ).first()


def list_intakes(
    db: Session,
    account_id: int,
    status: Optional[str] = None,
    keyword: Optional[str] = None,
    skip: int = 0,
    limit: int = 20,
) -> Tuple[int, list]:
    """分页查询收件，返回 (总数, 记录列表)"""
    query = db.query(InvoiceIntake).filter(InvoiceIntake.account_id == account_id)
    if status:
        query = query.filter(InvoiceIntake.status == status)
    if keyword:
        pattern = f"%{keyword.strip()}%"
        query = query.filter(or_(
            InvoiceIntake.invoice_no.like(pattern),
            InvoiceIntake.counterparty_name.like(pattern),
            InvoiceIntake.original_filename.like(pattern),
        ))
    total = query.count()
    items = query.order_by(InvoiceIntake.created_at.desc(), InvoiceIntake.id.desc()) \
        .offset(skip).limit(limit).all()
    return total, items
