"""Read-only invoice identity conflict, shared by impact planning and record writers."""
from typing import Any, Optional

import models
from sqlalchemy import or_
from errors import BusinessError, ErrorCode


def _find_invoice_conflict(db: Any, account_id: int, invoice_no: str,
                           invoice_code: str, exclude_id: Optional[int] = None):
    """按（代码+号码）或（无代码+号码）查同账本重复；不跨账本。"""
    query = db.query(models.Invoice).filter(models.Invoice.account_id == account_id)
    if invoice_code:
        query = query.filter(models.Invoice.invoice_code == invoice_code,
                             models.Invoice.invoice_no == invoice_no)
    else:
        query = query.filter(models.Invoice.invoice_no == invoice_no,
                             or_(models.Invoice.invoice_code.is_(None),
                                 models.Invoice.invoice_code == ""))
    if exclude_id is not None:
        query = query.filter(models.Invoice.id != exclude_id)
    return query.first()


def _raise_invoice_duplicate(existing, invoice_no: str, invoice_code: str) -> None:
    raise BusinessError(
        code=ErrorCode.INVOICE_DUPLICATE_NUMBER,
        data={"invoice_number": invoice_no, "invoice_code": invoice_code or "",
              "invoice_id": existing.id,
              "existing_id": existing.id,
              "existing_invoice_no": existing.invoice_no,
              "existing_invoice_code": existing.invoice_code or "",
              "counterparty_name": existing.counterparty_name},
    )


def require_unique_invoice_number(db, account_id, invoice_no, invoice_code, *, exclude_id=None):
    """Reject a genuine same-account identity collision; never allocate or write a number."""
    conflict = _find_invoice_conflict(db, account_id, invoice_no, invoice_code, exclude_id=exclude_id)
    if conflict is not None:
        _raise_invoice_duplicate(conflict, invoice_no, invoice_code)
