"""税务核对读侧：向路由层提供核对执行入口，路由层不直接持有引擎。"""


def execute_tax_check(db, account_id: int, period: str, filters: dict):
    from engine_tax_check import TaxCheckEngine

    return TaxCheckEngine(db, account_id).execute(period, filters)
