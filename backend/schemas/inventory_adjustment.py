from pydantic import BaseModel, Field
from typing import Literal, Optional
from datetime import datetime


class InventoryAdjustmentCreate(BaseModel):
    product_id: int
    quantity: int = Field(..., description="调整数量（正=入库，负=出库）")
    reason: str = Field(pattern=r"^(inventory_count|spoilage|exchange|other)$")
    notes: str = ""


class InventoryAdjustmentOut(BaseModel):
    id: int
    account_id: int
    product_id: int
    quantity: int
    reason: str
    notes: str
    operator: str
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class InventoryAdjustmentOriginalReceiptOut(BaseModel):
    """Exact immutable adjustment receipt; unknown historical facts remain null."""

    model_config = {"extra": "forbid", "strict": True}

    adjustment_id: int
    stock_move_id: int
    product_id: int
    adjust_date: str
    delta: str
    direction: Literal["gain", "loss"]
    amount: str
    target_quantity: str | None
    transition_voucher_id: int
    approval_voucher_id: int | None
    approval_date: str | None
    original_facts_available: bool


class InventoryAdjustmentCurrentOut(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    quantity: str
    total_value: str
    average_cost: str
    reversed: bool
    posting_status: Literal["posted", "reversed", "needs_review"]
    approval_voucher_id: int | None
    approval_date: str | None


class InventoryAdjustmentReadOut(BaseModel):
    """Successful ID lookup only. Missing/mismatched original is an error."""

    model_config = {"extra": "forbid", "strict": True}

    found: Literal[True]
    original_receipt: InventoryAdjustmentOriginalReceiptOut
    current: InventoryAdjustmentCurrentOut
