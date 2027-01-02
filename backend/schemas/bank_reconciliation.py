"""Exact read responses of the existing bank reconciliation route.

Keep each existing branch distinct. In particular, no optional field with
a default may synthesize an id, a selected statement, or an unknown balance.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from enums import BankEntryKind


class _ExactRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BankStatementLineReadOut(_ExactRead):
    id: int
    transaction_date: str
    amount: float
    description: str | None
    matched_tx_ids: list[int] | None


class BankStatementReadOut(_ExactRead):
    # Original GET's exact wire. Historical missing observations stay NULL.
    id: int
    bank_account_id: int
    period_start: str
    period_end: str
    opening_balance: float | None
    closing_balance: float | None
    basis_source_type: str | None
    basis_source_detail: str | None
    basis_confirmed: bool | None
    lines: list[BankStatementLineReadOut]


class StatementCandidateOut(_ExactRead):
    statement_id: int
    period_start: str
    period_end: str
    basis_confirmed: bool | None
    closing_balance: str | None
    eligible: bool
    reason_code: str | None


class ReconciliationArchivedMatchOut(_ExactRead):
    line_id: int
    matched_tx_ids: list[int]
    match_group_id: int | None
    is_fee: bool


class _ItemEvidence(_ExactRead):
    id: int
    item_type: str
    amount: float
    direction: str
    resolved: bool | None
    action: str | None
    notes: str | None
    fee_kind: str | None
    fee_basis: str | None
    fee_confirmed_by: str | None
    generated_move_id: int | None


class HistoricalReconciliationItemOut(_ItemEvidence):
    source_ids: list[int] | None


class ActiveReconciliationItemOut(_ItemEvidence):
    legacy_fee_unverified: bool
    statement_line_id: int | None
    statement_line_date: str | None
    statement_line_description: str | None
    fee_suggestion: Literal[BankEntryKind.BANK_FEE, BankEntryKind.INTEREST_INCOME] | None
    can_confirm_fee: bool


class ReconciliationHistoryOut(_ExactRead):
    id: int
    status: str | None
    statement_id: int | None
    superseded_by_id: int
    supersedes_id: int | None
    correction_reason: str | None
    correction_operator: str | None
    archived_matches: list[ReconciliationArchivedMatchOut] | None
    book_balance: float | None
    statement_balance: float | None
    adjusted_book: float | None
    adjusted_statement: float | None
    balanced: bool
    items: list[HistoricalReconciliationItemOut]


class _CommonReconciliationRead(_ExactRead):
    exists: bool
    bank_account_id: int | None
    statement_id: int | None
    statement_imported: bool
    statement_ids: list[int]
    eligible_statement_ids: list[int]
    statement_candidates: list[StatementCandidateOut]
    requires_bank_account: bool
    requires_statement_selection: bool
    book_balance_scope: Literal["bank_account", "unknown"]
    book_balance: float | None
    statement_balance: float | None
    adjusted_book: float | None
    adjusted_statement: float | None
    balanced: bool
    legacy_pending: bool
    can_reconcile: bool
    can_confirm: bool
    can_generate: bool
    can_force_match: bool
    can_revise: bool
    history: list[ReconciliationHistoryOut]
    items: list[ActiveReconciliationItemOut]
    reason_code: str | None


class NoSelectedBankReconciliationOut(_CommonReconciliationRead):
    exists: Literal[False]
    bank_account_id: None
    requires_bank_account: Literal[True]
    reason_code: Literal["bank_account_required"]


class _SelectedBankRead(_CommonReconciliationRead):
    bank_account_id: int
    requires_bank_account: Literal[False]
    actual_book_balance: float | None


class ReconciliationConflictOut(_SelectedBankRead):
    exists: Literal[True]
    legacy_pending: Literal[True]
    reconciliation_ids: list[int]
    reason_code: Literal["reconciliation_history_conflict"]


class LegacyReconciliationOut(_SelectedBankRead):
    exists: Literal[True]
    legacy_pending: Literal[True]
    statement_id: None
    id: int
    period: str
    status: Literal["pending_review"]
    legacy_status: str | None
    reason_code: Literal["legacy_statement_unknown"]


class UncreatedReconciliationOut(_SelectedBankRead):
    exists: Literal[False]
    selected_candidate_id: int | None


class ActiveReconciliationOut(_SelectedBankRead):
    exists: Literal[True]
    id: int
    period: str
    status: str | None
    statement_id: int
    selected_candidate_id: int | None
    saved_statement_id: int
    supersedes_id: int | None
    correction_reason: str | None


BankReconciliationReadOut = (
    NoSelectedBankReconciliationOut | ReconciliationConflictOut |
    LegacyReconciliationOut | UncreatedReconciliationOut | ActiveReconciliationOut
)
