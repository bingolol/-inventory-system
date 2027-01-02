"""Introduce explicit read-only fact contracts for the funds reconciliation owners."""
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence


class _FactView:
    """Select existing snapshot references, never query or mutate the source."""
    __slots__ = ()

    @classmethod
    def from_facts(cls, facts):
        return cls(**{field.name: getattr(facts, field.name) for field in fields(cls)})


@dataclass(frozen=True, slots=True)
class CashCheckFacts(_FactView):
    ledger_id: int | None
    ledger_view: dict
    bank_tx_by_id: Mapping
    cash_flows: Sequence[Any]
    effective_debit_total: Callable
    effective_settlement: Callable
    originals_by_source: Mapping
    payments: Sequence[Any]
    receipts: Sequence[Any]
    voucher_views: Callable


@dataclass(frozen=True, slots=True)
class BankBalanceFacts(_FactView):
    account: Any
    account_id: int
    as_of: date | None
    db: Any
    ledger_id: int | None
    ledger_view: dict
    account_codes: Mapping
    bank_accounts: Sequence[Any]
    bank_balance_snapshot: Mapping | None
    bank_transactions: Sequence[Any]
    cash_flows: Sequence[Any]
    gl_balances: Mapping[str, Decimal]
    ledger_moves: Sequence[Any]
    lines_by_move: Mapping
    moves_by_id: Mapping
    opening_balances: Sequence[Any]
    originals_by_source: Mapping
    payments: Sequence[Any]
    receipts: Sequence[Any]
    reversed_ids: set
    voucher_views: Callable


@dataclass(frozen=True, slots=True)
class SettlementCheckFacts(_FactView):
    ledger_id: int | None
    ledger_view: dict
    account_codes: Mapping
    cash_matches: Mapping
    effective_originals: Callable
    effective_settlement_lines: Callable
    lines_by_move: Mapping
    originals_by_source: Mapping
    reversals_by_original: Mapping
    voucher_views: Callable


@dataclass(frozen=True, slots=True)
class OrderCheckFacts(_FactView):
    account: Any
    account_id: int
    as_of: date | None
    db: Any
    ledger_id: int | None
    ledger_view: dict
    moves_by_id: Mapping


@dataclass(frozen=True, slots=True)
class ReceivableCheckFacts(_FactView):
    account: Any
    account_id: int
    ar_gl_lines: Callable
    as_of: date | None
    customer: Callable
    db: Any
    effective_originals: Callable
    effective_settlement_lines: Callable
    gl_balances: Mapping[str, Decimal]
    ledger_id: int | None
    ledger_view: dict
    moves_by_id: Mapping
    opening_balances: Sequence[Any]
    products: Mapping
    receipts: Sequence[Any]
    sale_items: Mapping
    sale_orders: Sequence[Any]
    sale_returns: Sequence[Any]
    voucher_views: Callable


@dataclass(frozen=True, slots=True)
class PayableCheckFacts(_FactView):
    account: Any
    account_id: int
    ap_gl_lines: Callable
    as_of: date | None
    db: Any
    ledger_id: int | None
    ledger_view: dict
    moves_by_id: Mapping
    opening_balances: Sequence[Any]
    payments: Sequence[Any]
    products: Mapping
    purchase_items: Mapping
    purchase_orders: Sequence[Any]
    purchase_returns: Sequence[Any]
