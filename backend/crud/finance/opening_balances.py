"""期初余额查询"""

from datetime import datetime
from typing import Any
from sqlalchemy.orm import Session
import models
from utils import get_or_404, to_decimal
from account_codes import (
    ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION,
    ACCUMULATED_DEPRECIATION, BANK_DEPOSITS, CASH_ON_HAND, FIXED_ASSETS,
    INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS, PAID_IN_CAPITAL,
    PROFIT_DISTRIBUTION, TAXES_PAYABLE,
)
from reports.definitions.balance_sheet import TAX_PAYABLE_FIELD


# 期初过账与报表核对共用这份字段、科目和方向。报表金额只从总账取。
OPENING_DEBITS = (
    (CASH_ON_HAND, "cash_balance"), (BANK_DEPOSITS, "bank_balance"),
    (ACCOUNTS_RECEIVABLE, "accounts_receivable"), (INVENTORY_GOODS, "inventory_value"),
    (FIXED_ASSETS, "fixed_assets_original"), (INTANGIBLE_ASSETS, "intangible_assets_original"),
)
OPENING_CREDITS = (
    (ACCUMULATED_DEPRECIATION, "accumulated_depreciation"),
    (ACCUMULATED_AMORTIZATION, "accumulated_amortization"),
    (ACCOUNTS_PAYABLE, "accounts_payable"), (TAXES_PAYABLE, TAX_PAYABLE_FIELD),
    (LONG_TERM_LOANS, "long_term_borrowings"), (PAID_IN_CAPITAL, "paid_in_capital"),
    (PROFIT_DISTRIBUTION, "retained_earnings"),
)


def opening_ledger_entries(source: Any, suffix: str = "") -> list[dict]:
    """期初各字段 → 应过账分录（借贷方向由金额正负号决定）。

    借类科目（OPENING_DEBITS）正数记借方、负数记贷方；
    贷类科目（OPENING_CREDITS）正数记贷方、负数记借方：亏损期初的
    未分配利润为负数，应记借方 4104，不能按「只取正数」丢掉。
    过账（CreateOpeningBalanceHandler）与报表读侧（require_posted_opening）
    共用本函数，保证同一份期初在两边得到同一方向。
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


def get_opening_balance(db: Session, account_id: int, opening_balance_id: int):
    return get_or_404(db, models.OpeningBalance, opening_balance_id, account_id,
                      extra_filters=[models.OpeningBalance.is_reversed == False])


def get_opening_balance_by_date(db: Session, account_id: int, date: str):
    return db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == account_id,
        models.OpeningBalance.date_l1 == datetime.strptime(date, "%Y-%m-%d").date(),
        models.OpeningBalance.is_reversed == False,
    ).first()


def list_opening_balances(db: Session, account_id: int):
    return db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == account_id,
        models.OpeningBalance.is_reversed == False,
    ).order_by(models.OpeningBalance.date_l1.desc()).all()


def get_latest_opening_balance(db: Session, account_id: int, date: str = None):
    query = db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == account_id,
        models.OpeningBalance.is_reversed == False,
    )
    if date:
        query_date = datetime.strptime(date, "%Y-%m-%d").date()
        query = query.filter(models.OpeningBalance.date_l1 <= query_date)
    return query.order_by(models.OpeningBalance.date_l1.desc()).first()
