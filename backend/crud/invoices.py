"""发票 CRUD（只读查询）

写操作已迁移至 commands 层（CreateInvoice/UpdateInvoice/DeleteInvoice）。
本模块仅保留 list/get 查询函数，供 routers 直接调用。
税务报表逻辑由 crud/finance/tax_declarations.py（aggregate_vat_invoices）
和 routers/tax.py（_calculate_tax_data）实现，单一真相源。
"""

import logging
from sqlalchemy.orm import Session
import models
from utils import get_or_404
from utils.period import quarter_bounds

logger = logging.getLogger("inventory")


def list_invoices(db: Session, account_id: int, skip: int = 0, limit: int = 100, direction: str = None, invoice_type: str = None, year: int = None, quarter: int = None):
    q = db.query(models.Invoice).filter(models.Invoice.account_id == account_id)
    if direction:
        q = q.filter(models.Invoice.direction == direction)
    if invoice_type:
        q = q.filter(models.Invoice.invoice_type == invoice_type)
    if year and quarter:
        quarter_start, quarter_end = quarter_bounds(year, quarter)
        q = q.filter(models.Invoice.issue_date_l1 >= quarter_start, models.Invoice.issue_date_l1 < quarter_end)
    total = q.count()
    items = q.order_by(models.Invoice.issue_date_l1.desc()).offset(skip).limit(limit).all()
    return total, items


def get_invoice(db: Session, account_id: int, invoice_id: int):
    return get_or_404(db, models.Invoice, invoice_id, account_id)


def get_active_invoice_by_no(db: Session, account_id: int, invoice_no: str):
    return db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.invoice_no == invoice_no,
        models.Invoice.is_reversed == False,
    ).first()
