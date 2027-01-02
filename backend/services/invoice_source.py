"""Read-only resolver for an invoice's explicit, real same-book business link."""
import models
from errors import BusinessError, ErrorCode


def resolve_invoice_source_link(db, account_id, typ, identity):
    mapping={"sale_order":models.SaleOrder,"purchase_order":models.PurchaseOrder,"expense":models.Expense,"fixed_asset":models.FixedAsset}
    if typ is None and identity is None:return None
    model=mapping.get(typ)
    if model is None or type(identity) is not int or identity<=0:raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details":"发票关联必须使用明确实际业务类型及ID"})
    row=db.query(model).filter_by(account_id=account_id,id=identity).one_or_none()
    if row is None:raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details":"原票关联业务不属于当前账套"})
    return row
