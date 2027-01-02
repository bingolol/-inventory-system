"""Invoice line master evidence, shared by reads and retained-line updates."""
from errors import BusinessError, ErrorCode
from models import Product
from utils import get_or_404


def require_invoice_item_product(db, invoice, product_id):
    """Only a real product of the actual invoice ledger can supply its name.

    A missing or foreign non-null historical link is a data-integrity conflict;
    neither the recorded ID nor a related ORM object is an ownership proof.
    """
    try:
        return get_or_404(db, Product, product_id, invoice.account_id)
    except BusinessError as error:
        if error.code != ErrorCode.PRODUCT_NOT_FOUND:
            raise
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": f"发票 #{invoice.id} 原商品主档归属无法在本账核实，请核对历史关联",
        }) from None
