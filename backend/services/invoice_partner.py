"""Read-only, account-scoped party resolution for a real invoice and its order."""
import models
from errors import BusinessError, ErrorCode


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
