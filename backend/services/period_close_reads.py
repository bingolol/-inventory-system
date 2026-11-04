"""结账读侧：向路由层提供子科目累计余额，路由层不直接持有引擎。"""
from datetime import datetime

from engine_period_close import PeriodCloseEngine


def list_subaccount_balances(db, ledger, code: str, close_dt: datetime):
    """列出 code 及其所有子科目的累计 (debit, credit)，供项目投入读侧取生产成本余额。"""
    return PeriodCloseEngine(db).list_subaccount_balances(ledger, code, close_dt)
