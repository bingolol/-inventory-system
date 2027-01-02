"""报表行取数和装配共用的纯策略：利润组合键、现金流项目与追溯窗口。

只依赖正向报表定义；不认识事实适配器、装配层、业务命令或数据库。
"""
from reports.cash_flow_lines import CF_NET_CODES


# 利润计算行由哪些取数键合成；子键金额按 IS_PROFIT_SIGNS 定号。
IS_COMPOSITE_KEYS = {
    'operating_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                         'selling_expenses', 'administrative_expenses', 'financial_expenses'),
    'gross_profit_total': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                           'selling_expenses', 'administrative_expenses', 'financial_expenses',
                           'non_operating_income', 'non_operating_expense'),
    'net_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                   'selling_expenses', 'administrative_expenses', 'financial_expenses',
                   'non_operating_income', 'non_operating_expense', 'income_tax_expense'),
}
# 计算利润行时，成本和费用要从收入中减去；单行报表仍按正数展示发生额。
IS_PROFIT_SIGNS = {
    'revenue': 1, 'cost_of_goods_sold': -1, 'tax_surcharges': -1,
    'selling_expenses': -1, 'administrative_expenses': -1, 'financial_expenses': -1,
    'non_operating_income': 1, 'non_operating_expense': -1, 'income_tax_expense': -1,
}


def cf_period(report: dict, column: str):
    """现金流水的追溯区间（字符串口径，与生成器一致）。"""
    periods = report.get('periods') or {}
    if column == 'prior_amount':
        return periods.get('prior_year_start'), periods.get('prior_year_end')
    if column == 'cumulative_amount':
        return periods.get('year_start'), report['period_end']
    return report['period_start'], report['period_end']


def cf_codes_for_row(keys) -> tuple[list[str], bool]:
    """一行的现金流水项目代码；期初/期末行需要带出期初余额。"""
    codes = []
    include_opening = False
    for key in keys:
        if key == 'beginning_cash':
            include_opening = True
        elif key == 'ending_cash':
            include_opening = True
            for code in CF_NET_CODES['net_cash_flow']:
                if code not in codes:
                    codes.append(code)
        elif key in CF_NET_CODES:
            for code in CF_NET_CODES[key]:
                if code not in codes:
                    codes.append(code)
        elif str(key).startswith('CF') and key not in codes:
            codes.append(key)
    return codes, include_opening
