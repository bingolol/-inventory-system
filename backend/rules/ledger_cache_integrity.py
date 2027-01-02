"""Integrity rule for derived GL caches, never a source of financial balances.

The caller independently proves the absence of original ledger facts. A nonzero
cache is a contradiction that blocks retirement, not evidence of a transaction.
"""


def ledger_balance_caches_empty(rows):
    return all(row.balance_l4 == row.debit_total_l4 == row.credit_total_l4 == 0 for row in rows)
