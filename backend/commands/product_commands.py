"""Compatibility exports for product master data and inventory count lifecycle.

Command classes and handlers are registered only in the owning modules. Existing
HTTP/MCP and in-process import paths keep the same class and function objects.
"""
from .product_master_commands import (
    CreateProduct as CreateProduct, CreateProductHandler as CreateProductHandler,
    UpdateProduct as UpdateProduct, UpdateProductHandler as UpdateProductHandler,
    DeleteProduct as DeleteProduct, DeleteProductHandler as DeleteProductHandler,
)
from .inventory_adjustment_commands import (
    AdjustInventory as AdjustInventory, AdjustInventoryHandler as AdjustInventoryHandler,
    ApproveInventoryAdjustment as ApproveInventoryAdjustment, ApproveInventoryAdjustmentHandler as ApproveInventoryAdjustmentHandler,
    PostInventoryApproval as PostInventoryApproval, PostInventoryApprovalHandler as PostInventoryApprovalHandler,
    ReverseInventoryAdjustment as ReverseInventoryAdjustment, ReverseInventoryAdjustmentHandler as ReverseInventoryAdjustmentHandler,
    ReverseInventoryVoucher as ReverseInventoryVoucher, ReverseInventoryVoucherHandler as ReverseInventoryVoucherHandler,
    _post_approval_voucher as _post_approval_voucher,
    _adjustment_move as _adjustment_move,
    _ledger_id_for as _ledger_id_for,
)
from services.inventory_adjustment_source import (
    APPROVAL_SOURCE_MODEL as APPROVAL_SOURCE_MODEL,
    GAIN_DISPOSITION as GAIN_DISPOSITION,
    LOSS_DISPOSITION_ACCOUNTS as LOSS_DISPOSITION_ACCOUNTS,
    approval_payload,
)

_approval_payload = approval_payload
