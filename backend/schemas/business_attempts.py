"""Input schemas for the supported durable business attempts."""
from schemas.order import (
    InventoryAttemptCreate, NoInvoicePurchaseCreate, NoInvoiceSaleCreate,
    PurchaseReturnCreate, SaleReturnCreate,
)

ATTEMPT_SCHEMAS = {
    "sale": NoInvoiceSaleCreate,
    "purchase": NoInvoicePurchaseCreate,
    "sale_return": SaleReturnCreate,
    "purchase_return": PurchaseReturnCreate,
    "inventory_adjust": InventoryAttemptCreate,
}
