"""损益科目汇总 — BR-23 统一科目清单的累计利润计算

月结所得税计提与利润表 `TAX_BASE_PROFIT` 共用此模块，确保损益科目变更时
所得税税基与报表利润总额同步。
"""

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from lineage import reads
from models_finance import AccountMoveLine
from utils import Q2
from utils.price import ROUND_HALF_UP
from account_codes import ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, FINANCIAL_EXPENSES, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE

class ProfitSnapshot(Protocol):
    """Only the business-period profit facts needed by this calculation."""

    def pnl_dc_prefix(self, code: str, start: datetime, end: datetime) -> tuple[Decimal, Decimal]: ...

# ── 损益科目清单（BR-23 全覆盖，单一真相源）──

REVENUE_CODES = [MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME]
COST_CODES = [MAIN_BUSINESS_COST]
EXPENSE_CODES = [ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE]
NON_OP_INCOME_CODES = [NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS]
NON_OP_EXPENSE_CODES = [NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE]


@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
def compute_cumulative_profit(
    snapshot: ProfitSnapshot,
    start_dt: datetime,
    end_dt: datetime,
) -> Decimal:
    """计算累计利润（利润总额 = 收入 - 成本 - 费用 + 营业外收入 - 营业外支出）

    月结所得税计提与利润表 `TAX_BASE_PROFIT` 共用此函数。所有损益科目按前缀
    聚合，父科目与子科目一次算对——没有「主科目为 0 再回退子科目」的分支。
    """

    # 收入 = 主营业务收入(6001) + 其他业务收入(6051)，贷方 - 借方
    revenue = Decimal("0")
    for code in REVENUE_CODES:
        d, c = snapshot.pnl_dc_prefix(code, start_dt, end_dt)
        revenue += c - d

    # 成本 = 主营业务成本(6401)，借方 - 贷方
    cogs = Decimal("0")
    for code in COST_CODES:
        d, c = snapshot.pnl_dc_prefix(code, start_dt, end_dt)
        cogs += d - c

    # 费用 = 管理费用(6601) + 销售费用(6602) + 财务费用(6603) + 税金及附加(6403)
    # 6403 子科目（640302/303/304）由前缀聚合覆盖，不再单独回退。
    expenses = Decimal("0")
    for code in EXPENSE_CODES:
        d, c = snapshot.pnl_dc_prefix(code, start_dt, end_dt)
        expenses += d - c

    # 营业外收入 = 税收减免(6301) + 资产处置收益(6111)，贷方 - 借方
    non_op_income = Decimal("0")
    for code in NON_OP_INCOME_CODES:
        d, c = snapshot.pnl_dc_prefix(code, start_dt, end_dt)
        non_op_income += c - d

    # 营业外支出 = 营业外支出(6701) + 税收滞纳金明细(6711)，借方 - 贷方
    non_op_expense = Decimal("0")
    for code in NON_OP_EXPENSE_CODES:
        d, c = snapshot.pnl_dc_prefix(code, start_dt, end_dt)
        non_op_expense += d - c

    profit = (revenue - cogs - expenses + non_op_income - non_op_expense).quantize(Q2, rounding=ROUND_HALF_UP)
    return profit
