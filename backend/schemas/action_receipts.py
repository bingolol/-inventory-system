"""Public action receipts from the exact existing command/source results.

These types validate returned facts; they neither supply missing data nor change a
command's write, authorization, confirmation, replay or accounting policy.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from schemas.inventory_adjustment import InventoryAdjustmentReadOut


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AccountRetirementOut(_Receipt):
    message: str
    account_id: int
    retired: Literal[True]


class AccountMemberRevocationOut(_Receipt):
    account_id: int
    user_id: int
    username: str
    default_account_moved: bool
    new_default_account_id: int | None


class _TaxpayerIdentityChange(_Receipt):
    superseded_record_id: int
    account_id: int
    taxpayer_type: str
    effective_date: str
    basis: str
    confirmation_status: str


class TaxpayerIdentityConfirmationOut(_TaxpayerIdentityChange):
    record_id: int
    confirmed_at: str
    account_taxpayer_type: str


class TaxpayerIdentityCorrectionOut(_TaxpayerIdentityChange):
    correction_id: int


class ImageRetirementOut(_Receipt):
    message: str


class ReconciliationRevisionOut(_Receipt):
    id: int
    period: str
    bank_account_id: int
    statement_id: int
    book_balance_scope: Literal["bank_account"]
    supersedes_id: int | None
    book_balance: float
    statement_balance: float
    adjusted_book: float
    adjusted_statement: float
    balanced: bool
    status: str
    idempotent_replay: bool


class ReconciliationFeeConfirmationOut(_Receipt):
    id: int
    item_id: int
    statement_line_id: int
    fee_kind: str
    idempotent_replay: bool


class InventoryApprovalOut(_Receipt):
    message: str
    product_id: int
    adj_id: int
    move_id: int
    move_type: str
    direction: str
    amount: str


class InventoryReversalOut(InventoryAdjustmentReadOut):
    message: str
    product_id: int
    adj_id: int
    journal_reversed: Literal[True]
    approval_reversed: bool


class OpeningBankAllocationOut(_Receipt):
    bank_account_id: int
    amount: str
    allocation_id: int


class OpeningBankBindingOut(_Receipt):
    opening_id: int
    bank_allocation_status: str
    bank_items: list[OpeningBankAllocationOut]
    idempotent_replay: bool
    opening_reversed: bool


class OpeningBalanceReadOut(_Receipt):
    """Read original JSON amounts (already encoded by FastAPI), including unknown history."""

    id: int
    account_id: int
    date: str | None
    cash_balance: int | float | None
    bank_balance: int | float | None
    bank_allocation_status: str | None
    bank_allocation_evidence_status: str
    bank_items: list[OpeningBankAllocationOut]
    can_bind: bool
    bind_reason_code: str | None
    accounts_receivable: int | float | None
    inventory_value: int | float | None
    fixed_assets_original: int | float | None
    accumulated_depreciation: int | float | None
    intangible_assets_original: int | float | None
    accumulated_amortization: int | float | None
    accounts_payable: int | float | None
    tax_payable: int | float | None
    long_term_borrowings: int | float | None
    paid_in_capital: int | float | None
    retained_earnings: int | float | None
    journal_move_id: int | None
    created_at: str | None
    updated_at: str | None


class OpeningBalanceCreatedDataOut(OpeningBalanceReadOut):
    existing_fact_readback: bool


class OpeningBalanceCreatedOut(_Receipt):
    success: Literal[True]
    operation: Literal["create"]
    entity_type: Literal["opening_balance"]
    entity_id: int
    summary: str
    ai_hint: str
    data: OpeningBalanceCreatedDataOut
    changes: dict[str, object]


class _OpeningPreviewOriginal(_Receipt):
    id: int
    date: str


class _OpeningPreviewTotals(_Receipt):
    bank_balance: str | None
    inventory_value: str | None
    total_assets: str | None
    total_liabilities: str | None
    total_equity: str | None


class OpeningPreviewOriginalOut(_OpeningPreviewTotals):
    id: int
    date: str


class OpeningPreviewReviewOut(_Receipt):
    account_id: int
    ledger_uid: str
    expected_current_ids: list[int]
    expected_preview_fingerprint: str


class OpeningPreviewBeforeOut(_Receipt):
    opening_bank_balance: str | None
    opening_inventory_value: str | None
    opening_total_assets: str | None
    opening_total_liabilities: str | None
    opening_total_equity: str | None
    bank_accounts_total: str | None
    inventory_quantity: str | None
    inventory_stock_value: str | None
    ledger_1002: str | None
    ledger_1405: str | None


class OpeningPreviewBankItemOut(_Receipt):
    bank_account_id: int
    amount: str


class OpeningPreviewAfterOut(_OpeningPreviewTotals):
    date: str
    bank_accounts_total: str | None
    bank_pending_amount: str | None
    bank_items: list[OpeningPreviewBankItemOut]
    inventory_quantity: str | None
    inventory_stock_value: str | None
    ledger_1002: str | None
    ledger_1405: str | None


class OpeningPreviewChangesOut(_OpeningPreviewTotals):
    inventory_quantity: str | None
    inventory_stock_value: str | None


class OpeningPreviewBusinessTypeOut(_Receipt):
    source_type: str | None
    label: str
    count: int


class OpeningPreviewImpactOut(_Receipt):
    openings: list[_OpeningPreviewOriginal]
    outbound_stock_moves: int
    inbound_or_cost_stock_moves: int
    business_moves: int
    business_move_types: list[OpeningPreviewBusinessTypeOut]
    bank_transactions: int
    closed_periods: list[str]
    impact_summary: str


class OpeningPreviewBlockedReasonOut(_Receipt):
    kind: str
    code: str
    message: str


class OpeningPreviewCheckFailureOut(_Receipt):
    kind: str
    message: str
    # The original bank-cache comparison failures have no individual opening
    # number. Keep it omitted on those exact legacy response variants.
    opening_id: int | None = None


class OpeningPreviewStockItemOut(_Receipt):
    product_id: int
    product_name: str | None
    quantity: int
    unit_cost: str
    amount: str


class OpeningBalancePreviewOut(_Receipt):
    date: str
    action: Literal["create", "replace", "blocked"]
    can_apply: bool
    requires_confirm: bool
    balanced: bool
    has_existing: bool
    total_assets: str | None
    total_liabilities: str | None
    total_equity: str | None
    existing_openings: list[OpeningPreviewOriginalOut]
    review: OpeningPreviewReviewOut | None
    before: OpeningPreviewBeforeOut | None
    after: OpeningPreviewAfterOut
    changes: OpeningPreviewChangesOut | None
    impact: OpeningPreviewImpactOut | None
    impact_summary: str | None
    blocked_reasons: list[OpeningPreviewBlockedReasonOut]
    check_failures: list[OpeningPreviewCheckFailureOut]
    affected_periods: list[str]
    items: list[OpeningPreviewStockItemOut]


class _PairingPublicReceipt(_Receipt):
    pairing_id: str
    account_id: int
    ledger_uid: str
    client_name: str
    access: str


class PairingCreatedOut(_PairingPublicReceipt):
    status: Literal["pending"]
    code: str
    expires_at: datetime


class PairingApprovedOut(_PairingPublicReceipt):
    status: Literal["approved"]
    launch_config: None


class PairingInactiveOut(_PairingPublicReceipt):
    """Pending and ended grants never expose a code, expiry or launch data."""

    status: Literal["pending", "expired", "revoked"]


class PairingGrantListOut(_Receipt):
    """The existing public owner-grants wire contract, not stored credentials."""

    items: list[PairingApprovedOut | PairingInactiveOut]


class TaxDeclarationReceiptIdentity(BaseModel):
    """The actual common version identity in three distinct tax command results.

    VAT policy facts, surcharge journal/cascade facts, CIT estimates and the
    original replay declaration are the command's existing public data. Keep
    them intact, without imposing a second accounting DTO or inventing keys.
    Only the common version ID is required by all consumers.
    """

    model_config = ConfigDict(extra="allow", strict=True)
    id: int = Field(gt=0)


class TaxDeclarationWriteReceiptOut(_Receipt):
    ok: Literal[True]
    data: TaxDeclarationReceiptIdentity


class TemplateSheetOut(_Receipt):
    sheet: str
    line_count: int
    columns: list[str]


class TemplateLayoutOut(_Receipt):
    filename: str
    sha256: str
    sheets: list[TemplateSheetOut]


class TemplateExportGateOut(_Receipt):
    ready: bool
    report_ready: bool
    # Blocker payloads differ by actual report check/live check/saved warning.
    blockers: list[dict]
    warning_count: int
    warning_counts: dict[str, int]
    note: str


class TemplatePreviewOut(_Receipt):
    ready: bool
    # The same dynamic three-statement document returned by the report service.
    report: dict
    gate: TemplateExportGateOut
    template: TemplateLayoutOut
    fingerprint: str
