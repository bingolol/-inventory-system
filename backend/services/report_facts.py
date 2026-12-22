"""报表取数契约 — 一个请求，一个事实包。

深模块的分界线在这里：外面只说「要看哪张表、哪一行、哪个窗口」，取数口
只回答「这些原料是什么」。中间怎么查、查几次、按什么顺序，都不出本层。

设计约束：
- **一个入口。** 适配器只有 `load(FactRequest) -> FactBundle` 一个方法；
  生产与测试适配器方法集完全相等，不存在「测试适配器少两个方法」的分叉。
- **三态显式。** 每个事实族都有三种状态：请求了且有值、请求了且为空
  （空元组/空字典）、**没请求**（`None`）。「没请求」不是「空」——装配读到
  `None` 必须显式失败，不许当成空数据继续算，那会把「没取」静默成「是零」。
- **请求由计划派生。** `FactRequest` 由报表定义与行次算出（见 `plan_request`），
  调用方不手写字段清单，也不懂「取这一行要查哪几张表」。
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from knowledge.report_rows import row_data_keys


@dataclass(frozen=True)
class FactRequest:
    """取数请求：这张表、这一行、这个窗口，要哪些事实族。

    每个字段都是显式声明，没有「默认全取」的捷径——全取会让每次下钻都把整本账
    的原料搬进内存，也会让「这一行到底用了什么」无法回答。
    """
    statement: str
    line_no: Optional[int]
    column: str
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    # 利润表取数键：这些键的凭证行定号金额
    pnl_keys: tuple = ()
    # 现金流：要哪些项目码、要不要带期初余额
    cf_codes: tuple = ()
    cf_include_opening: bool = False
    # 费用分类明细：要哪些费用行的分类分组
    expense_keys: tuple = ()
    # 期初余额：要哪些期初字段
    opening_keys: tuple = ()
    # 资产负债表引擎追溯
    want_balance_sheet_trace: bool = False
    # 库存流水按商品聚合
    want_stock_facts: bool = False
    # 按科目范围取凭证行的桶
    want_other_payable: bool = False
    want_inventory: bool = False
    want_tax_payable: bool = False
    want_retained_year: bool = False
    want_pl_fallback: bool = False
    # 营业外分类行 / 所得税费用凭证行
    want_non_operating: bool = False
    want_income_tax_expense: bool = False
    # 下钻到发票（收入行）
    want_revenue_invoices: bool = False

    def describe(self) -> str:
        """给错误信息用的自述：缺原料时能一眼看出这次要了什么。"""
        parts = [f'{self.statement}@{self.column}']
        if self.line_no is not None:
            parts.append(f'行 {self.line_no}')
        if self.start is not None or self.end is not None:
            parts.append(f'窗口 {self.start}~{self.end}')
        return ' '.join(parts)


@dataclass(frozen=True)
class FactBundle:
    """一次取回的全部原料。

    `None` 表示「这次请求没要」，空元组/空字典表示「要了但是没有」。
    两者必须分开：装配读到 `None` 就是计划与取数口不一致，属于缺陷，要报错；
    读到空集合才是「这一行确实没有这个事实」。
    """
    # 凭证行原料：{aml_id: AmlLine}，覆盖本次请求引用到的全部行
    ledger_lines: Optional[dict] = None
    # 资产负债表引擎追溯：字段键 → {value, contributions}
    balance_sheet_trace: Optional[dict] = None
    # 库存流水按商品聚合
    stock_facts: Optional[tuple] = None
    # 期初余额：{期初字段键: OpeningFacts}
    opening_facts: Optional[dict] = None
    # 利润表取数键 → {aml_id: Decimal}
    pnl_amounts: Optional[dict] = None
    # 营业外分类行
    non_operating_lines: Optional[tuple] = None
    # 所得税费用凭证行
    income_tax_expense_lines: Optional[tuple] = None
    # 现金流：期初余额 + 流水条目
    cash_flow_facts: Optional[object] = None
    # 其他应付款 / 存货 / 留存收益 / 损益回退的凭证行
    other_payable_lines: Optional[tuple] = None
    inventory_lines: Optional[tuple] = None
    tax_payable_facts: Optional[object] = None
    retained_year_lines: Optional[tuple] = None
    pl_fallback_lines: Optional[object] = None
    # 收入行下钻：销项票与其覆盖的凭证行
    revenue_invoices: Optional[tuple] = None
    # 费用行分类分组：{取数键: [ExpenseLineFact]}
    expense_lines: Optional[dict] = None


class MissingFactError(RuntimeError):
    """装配要了某族事实，但事实包里没有（请求没声明或适配器没给）。

    这不是「数据为空」，是计划与取数口脱节；继续算会把「没取」当成「是零」。
    """


def require_fact(bundle: FactBundle, name: str):
    """读一族事实；`None`（没请求）一律显式失败，空集合照常返回。"""
    value = getattr(bundle, name, None)
    if value is None:
        raise MissingFactError(
            f'取数口没有提供事实族 {name!r}：这一行的计划要它，但请求没声明或'
            f'适配器没实现。空数据请用空集合表达，不要用 None 表示「没有」。')
    return value


# ═══════════════════════════════════════════════════════════════
# 计划：把「这一行要什么」翻译成一个请求
# ═══════════════════════════════════════════════════════════════

# 装配策略需要的取数键（与 report_assembly.SPECIAL_ASSEMBLIES 的键一致）。
# 这里只登记「取这一行的组成项需要哪些事实族」，不登记怎么取。
_BUCKET_KEYS = {
    'other_payable': 'want_other_payable',
    'inventory': 'want_inventory',
    'tax_payable': 'want_tax_payable',
    'retained_earnings': 'want_retained_year',
    'non_operating_expense': 'want_non_operating',
    'tax_late_fee': 'want_non_operating',
    'income_tax_expense': 'want_income_tax_expense',
    'revenue': 'want_revenue_invoices',
}

# 一个装配策略除了自己那族事实，还会连带读别的族。连带关系写在这里，不写在
# 装配函数里（装配只声明它读什么，不负责猜「调用方有没有提前要」）：
# - 未分配利润行在「本年利润为 0」时要拆当期损益 → 连带损益回退原料；
# - 收入行走发票下钻，但「覆盖不到发票的凭证行」仍要按收入键取数 → 连带该键。
_IMPLIED_FLAGS = {
    'want_retained_year': ('want_pl_fallback',),
}

_IMPLIED_PNL_KEYS = {
    'want_revenue_invoices': ('revenue',),
}

# 费用行按分类分组的键：装配走 _expense_category_assembly
_EXPENSE_CATEGORY_KEYS = ('selling_expenses', 'administrative_expenses',
                          'financial_expenses')

# 现金流净额行与期初/期末行需要哪些项目码
_CF_OPENING_KEYS = ('beginning_cash', 'ending_cash')


def plan_request(report: dict, statement: str, row: dict, column: str,
                 start, end) -> FactRequest:
    """按报表行次表与装配策略，算出这一行要取哪些事实。

    这是「外面只说要看哪一行」的落点：调用方给表、行、列、窗口，这里决定
    要取什么。行次表调整后请求自动跟随，不需要改调用方。
    """
    from services.report_assembly import cf_codes_for_row, cf_period

    line_no = row.get('line_no')
    keys = row_data_keys(statement, line_no)
    flags = {name: False for name in (
        'want_other_payable', 'want_inventory', 'want_tax_payable',
        'want_retained_year', 'want_pl_fallback', 'want_non_operating',
        'want_income_tax_expense', 'want_revenue_invoices',
    )}
    pnl_keys = []
    expense_keys = []
    opening_keys = []
    cf_codes = []
    cf_include_opening = False

    if statement == 'balance_sheet':
        # 资产负债表：组成项来自引擎追溯 + 凭证行；存货/留存等走专门取数
        for key in keys:
            if key in _BUCKET_KEYS:
                flags[_BUCKET_KEYS[key]] = True
        if flags['want_inventory']:
            opening_keys.append('inventory_value_l1')
    elif statement == 'income_statement':
        # 组合行（营业利润/利润总额/净利润）要它的全部子键：装配按子键合并，
        # 所以子键的金额必须一起取回来——不取就会在装配时缺料。
        # 费用行同时要两样：`pnl_amounts` 里的同名键（组合行合并用）与
        # `expense_lines` 的分类分组（本行走特殊装配时用）。
        from services.report_assembly import IS_COMPOSITE_KEYS
        expanded = []
        for key in keys:
            expanded.extend(IS_COMPOSITE_KEYS.get(key, (key,)))
        for key in dict.fromkeys(expanded):
            pnl_keys.append(key)
            if key in _EXPENSE_CATEGORY_KEYS:
                expense_keys.append(key)
            if key in _BUCKET_KEYS:
                flags[_BUCKET_KEYS[key]] = True
    elif statement == 'cash_flow_statement':
        cf_start, cf_end = cf_period(report, column)
        cf_codes, cf_include_opening = cf_codes_for_row(keys)
        start, end = cf_start, cf_end

    # 装配策略的连带依赖：某族事实被要了，它读的另一族也要一起要
    for flag, implied in _IMPLIED_FLAGS.items():
        if flags.get(flag):
            for name in implied:
                flags[name] = True
    for flag, implied in _IMPLIED_PNL_KEYS.items():
        if flags.get(flag):
            for key in implied:
                if key not in pnl_keys:
                    pnl_keys.append(key)

    return FactRequest(
        statement=statement, line_no=line_no, column=column,
        start=start, end=end,
        pnl_keys=tuple(dict.fromkeys(pnl_keys)),
        cf_codes=tuple(cf_codes),
        cf_include_opening=cf_include_opening,
        expense_keys=tuple(dict.fromkeys(expense_keys)),
        opening_keys=tuple(dict.fromkeys(opening_keys)),
        want_balance_sheet_trace=(statement == 'balance_sheet'),
        want_stock_facts=(statement == 'balance_sheet'),
        **flags,
    )
