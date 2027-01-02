"""Opening-balance field identity and signed ledger-entry projection.

The opening model's field names are not entity identifiers or report keys.
The independent reconciliation can consume the mapping without using this
posting projection as its independent calculation.
"""
from typing import Any

from utils import to_decimal
from operation_result import EntityType
from account_codes import (
    ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION,
    ACCUMULATED_DEPRECIATION, BANK_DEPOSITS, CASH_ON_HAND, FIXED_ASSETS,
    INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS, PAID_IN_CAPITAL,
    PROFIT_DISTRIBUTION, TAXES_PAYABLE,
)


# 期初原始余额字段、对应总账科目及常态借贷方向。
OPENING_DEBITS = (
    (CASH_ON_HAND, "cash_balance"), (BANK_DEPOSITS, "bank_balance"),
    (ACCOUNTS_RECEIVABLE, "accounts_receivable"), (INVENTORY_GOODS, "inventory_value"),
    (FIXED_ASSETS, "fixed_assets_original"), (INTANGIBLE_ASSETS, "intangible_assets_original"),
)
OPENING_CREDITS = (
    (ACCUMULATED_DEPRECIATION, "accumulated_depreciation"),
    (ACCUMULATED_AMORTIZATION, "accumulated_amortization"),
    (ACCOUNTS_PAYABLE, "accounts_payable"), (TAXES_PAYABLE, EntityType.TAX_PAYABLE.value),
    (LONG_TERM_LOANS, "long_term_borrowings"), (PAID_IN_CAPITAL, "paid_in_capital"),
    (PROFIT_DISTRIBUTION, "retained_earnings"),
)


OPENING_FIELDS = tuple(field for _code, field in (*OPENING_DEBITS, *OPENING_CREDITS))


def opening_ledger_entries(source: Any, suffix: str = "") -> list[dict]:
    """期初各字段 → 应过账分录（借贷方向由金额正负号决定）。

    借类科目（OPENING_DEBITS）正数记借方、负数记贷方；
    贷类科目（OPENING_CREDITS）正数记贷方、负数记借方：亏损期初的
    未分配利润为负数，应记借方 4104，不能按「只取正数」丢掉。
    只转换传入的期初事实，不查账或过账。独立核对读取真实凭证，
    其独立金额计算仅引用字段和科目映射。
    """
    entries = []
    for fields, normal_side in ((OPENING_DEBITS, "debit"), (OPENING_CREDITS, "credit")):
        opposite_side = "credit" if normal_side == "debit" else "debit"
        for code, field in fields:
            raw = getattr(source, f"{field}{suffix}", None)
            if raw is None:
                continue
            amount = to_decimal(raw)
            if amount == 0:
                continue
            entries.append({
                "account_code": code,
                "field": field,
                "side": normal_side if amount > 0 else opposite_side,
                "amount": abs(amount),
            })
    return entries
