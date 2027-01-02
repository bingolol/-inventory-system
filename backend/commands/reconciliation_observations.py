"""Read-side adapter for business reconciliation; L4 is actual evidence only.

The service owns the independent expected values and history replay. This
command-layer export adapter only acquires the actual comparison observations;
it neither posts nor decides the independent amounts.
"""
from datetime import date
from typing import Any, Optional

from lineage import reads
from models import BankAccount, Inventory
from services.reconciliation_business import (
    ActualCacheObservations,
    read_business_check as compare_business_facts,
    resolve_as_of_and_day,
)


@reads(Inventory.quantity_l4)
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(BankAccount.balance_l4)
def read_actual_cache_observations(
    db: Any, account_id: int, *, include_current: bool,
) -> ActualCacheObservations:
    """Read one same-ledger current snapshot, or omit it for a dated comparison."""
    if not include_current:
        return ActualCacheObservations(inventory_snapshot=None, bank_balance_snapshot=None)
    inventory_snapshot = {
        row.product_id: {
            "quantity": row.quantity_l4,
            "average_cost": row.average_cost_l4,
            "total_value": row.total_value_l4,
        }
        for row in db.query(Inventory).filter(Inventory.account_id == account_id).all()
    }
    bank_balance_snapshot = {
        row.id: row.balance_l4
        for row in db.query(BankAccount).filter(BankAccount.account_id == account_id).all()
    }
    return ActualCacheObservations(inventory_snapshot, bank_balance_snapshot)


def read_business_check(db: Any, account_id: int, as_of: Optional[date],
                        as_of_day: date, period: str) -> dict:
    """Use current observations only for undated/current-or-future summary checks."""
    actual = read_actual_cache_observations(
        db, account_id, include_current=as_of is None or as_of_day >= date.today(),
    )
    return compare_business_facts(
        db, account_id, as_of, as_of_day, period, actual_observations=actual,
    )


def build_business_check(
    db: Any,
    account_id: int,
    as_of_date: Any = None,
    *,
    period: Optional[str] = None,
) -> dict:
    """Business check shared by reports, preview and fresh month-end release gates."""
    as_of, as_of_day = resolve_as_of_and_day(as_of_date)
    period = period or as_of_day.strftime("%Y-%m")
    return read_business_check(db, account_id, as_of, as_of_day, period)
