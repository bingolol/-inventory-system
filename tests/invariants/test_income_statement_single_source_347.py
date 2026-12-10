"""利润表行口径一致性锁（#347）。

「利润表某一行 = 哪些科目按什么方向合成」只应该在一处声明：DSL
（`reports/definitions/income_statement.py`）。本文件钉住「别处不再另写一份」：

- `_profit` 常量 ↔ income_statement 模块别名（同一对象，不许拆）；
- DSL 声明 ↔ `_profit` 常量（科目组成与方向一致）；
- **下钻取数计划从 DSL 编译**（`reports/pnl_plans.py`）：每个可下钻的取数键
  都有计划，且计划的科目/方向等于 DSL 声明——这是「删掉平行表」之后的替代锁，
  原来钉 `IS_SIMPLE_SOURCES` 的那几条在这里改成钉「计划由 DSL 派生」。

钉的是**科目集合与方向**，不是取数实现——DSL 引擎走 LedgerSnapshot 内存聚合、
_ledger_independent_profit 走 SQL 直查，两条路径必须保持独立（差异即对账证据）。
"""
from crud.finance import _profit
from crud.finance import income_statement as is_mod
from reports.definitions.income_statement import INCOME_STATEMENT
from reports.dsl import Formula
from reports.pnl_plans import all_planned_keys, plan_for
from helpers import field

DSL_KEYS = {f.key for f in INCOME_STATEMENT}

# 汇总行由 SUM_FIELDS 派生，不按科目取凭证行，因此没有取数计划。
SUMMARY_KEYS = {
    f.key for f in INCOME_STATEMENT
    if f.source.formula == Formula.SUM_FIELDS
}


def _field(key):
    return next(f for f in INCOME_STATEMENT if f.key == key)


def _dsl_codes(key):
    """从 DSL 声明里取该字段引用的全部科目编码（组合式取各 Part 的并集）。"""
    source = _field(key).source
    if source.formula == Formula.COMPOSITE:
        codes = []
        for part in source.parts:
            codes.extend(part.codes)
        return tuple(dict.fromkeys(codes))
    return tuple(source.codes or ())


def _dsl_parts(key):
    """组合式字段的每个 Part 各自的科目集合；非组合式返回单元素列表。

    必须逐 Part 验：组合式的各 Part 共用同一批科目（借贷两向各一条），
    只取并集时「某个 Part 少写一个科目」会被另一个 Part 掩盖。
    """
    source = _field(key).source
    if source.formula == Formula.COMPOSITE:
        return [set(part.codes) for part in source.parts]
    return [set(source.codes or ())]


def test_profit_constants_are_single_source():
    """income_statement 的常量必须是 _profit 的同一对象，不是逐字副本。"""
    assert is_mod._REVENUE_CODES is _profit.REVENUE_CODES
    assert is_mod._COST_CODES is _profit.COST_CODES
    assert is_mod._EXPENSE_CODES is _profit.EXPENSE_CODES
    assert is_mod._SURCHARGE_SUB_CODES is _profit.SURCHARGE_SUB_CODES
    assert is_mod._NON_OP_INCOME_CODES is _profit.NON_OP_INCOME_CODES
    assert is_mod._NON_OP_EXPENSE_CODES is _profit.NON_OP_EXPENSE_CODES


def test_revenue_codes_match_dsl():
    """营业收入行的 DSL 科目组成 == _profit.REVENUE_CODES。

    组合式字段的**每个 Part** 都必须等于同一组科目：借贷两向共用一份科目清单，
    任一向少写一个科目都会让收入/成本口径漂移，而并集仍可能看起来正确。
    """
    for index, part_codes in enumerate(_dsl_parts('revenue')):
        assert part_codes == set(_profit.REVENUE_CODES), (
            f'revenue 第{index}段的科目与 REVENUE_CODES 不一致: '
            f'{sorted(part_codes)} vs {sorted(_profit.REVENUE_CODES)}')


def test_cost_codes_match_dsl():
    """营业成本行的 DSL 科目组成 == _profit.COST_CODES。"""
    assert set(_dsl_codes('cost_of_goods_sold')) == set(_profit.COST_CODES)


def test_expense_codes_cover_dsl_expense_lines():
    """销售/管理/财务/税金及附加四行合起来 == _profit.EXPENSE_CODES。"""
    dsl = set()
    for key in ('selling_expenses', 'administrative_expenses',
                'financial_expenses', 'tax_surcharges'):
        dsl |= set(_dsl_codes(key))
    assert dsl == set(_profit.EXPENSE_CODES)


def test_surcharge_sub_codes_match_dsl_fallback():
    """税金及附加的子科目回退清单 == DSL SubaccountFallback 的声明。"""
    field = _field('tax_surcharges')
    assert field.transform is not None, '税金及附加行必须有 SubaccountFallback'
    # DSL 把回退子科目放在 subaccount_codes（transform 是 Source，不是独立类）
    assert tuple(field.transform.subaccount_codes) == tuple(_profit.SURCHARGE_SUB_CODES)


def test_non_operating_codes_match_dsl():
    """营业外收入/支出行的 DSL 科目组成 == _profit 的两组常量（逐 Part 验）。"""
    for index, part_codes in enumerate(_dsl_parts('non_operating_income')):
        assert part_codes == set(_profit.NON_OP_INCOME_CODES), (
            f'non_operating_income 第{index}段不一致: {sorted(part_codes)}')
    for index, part_codes in enumerate(_dsl_parts('non_operating_expense')):
        assert part_codes == set(_profit.NON_OP_EXPENSE_CODES), (
            f'non_operating_expense 第{index}段不一致: {sorted(part_codes)}')


# ═══ 取数计划从 DSL 编译（原「平行表 ↔ DSL」锁的替代） ═══

# 不按科目取凭证行的字段：汇总行由子字段求和，ESCAPE_HATCH 走自定义 resolver。
# 这两类没有取数计划，装配层按各自的专门策略处理。
NON_ROW_FORMULAS = {
    Formula.SUM_FIELDS,
    Formula.ESCAPE_HATCH,
}


def test_every_row_key_has_a_plan_except_summary_lines():
    """每个按科目取行的字段都必须有取数计划；汇总行与逃生口没有计划。"""
    planned = set(all_planned_keys())
    row_keys = {f.key for f in INCOME_STATEMENT
                if f.source.formula not in NON_ROW_FORMULAS}
    missing = row_keys - planned
    assert not missing, f'这些行有科目声明但没有取数计划: {sorted(missing)}'


def test_plan_parts_equal_dsl_declaration():
    """计划的科目与方向必须等于 DSL 声明——计划里多一个或少一个科目都红。

    这是「删掉 IS_SIMPLE_SOURCES 之后」的替代判据：以前比的是两张表，
    现在比的是「DSL 声明」与「从它编译出来的计划」。
    """
    problems = []
    for key in all_planned_keys():
        plan = plan_for(key)
        declared = {(code, part.side) for part in plan.parts for code in part.codes}
        expected = set()
        source = _field(key).source
        if source.formula == Formula.COMPOSITE:
            for part in source.parts:
                for code in part.codes:
                    expected.add((code, part.side))
        else:
            for code in source.codes or ():
                expected.add((code, 'net' if source.formula == Formula.PERIOD_NET
                              else 'debit'))
        if declared != expected:
            problems.append(
                f'{key}: 计划 {sorted(declared)} vs DSL {sorted(expected)}')
    assert not problems, problems


def test_plan_prefix_matches_dsl_prefix_switch():
    """计划的前缀开关必须等于 DSL 声明：子科目展开口径只由 DSL 决定。"""
    problems = []
    for key in all_planned_keys():
        plan = plan_for(key)
        source = _field(key).source
        if source.formula == Formula.COMPOSITE:
            continue  # 组合式的前缀是逐 Part 声明，已在 test_plan_parts_equal_dsl 里覆盖
        expected = source.prefix_match
        actual = plan.parts[0].prefix if plan.parts else False
        if actual != expected:
            problems.append(f'{key}: 计划 prefix={actual} vs DSL {expected}')
    assert not problems, problems


def test_plan_expense_categories_match_dsl():
    """费用明细键的类别集合必须等于 DSL 的 ExpenseCategory 声明。"""
    problems = []
    for key in all_planned_keys():
        plan = plan_for(key)
        field = _field(key)
        if field.source.formula != Formula.EXPENSE_CATEGORY:
            assert plan.kind != 'expense_category', f'{key} 不是费用类别行却编成了类别计划'
            continue
        if set(plan.categories) != set(field.source.expense_categories):
            problems.append(
                f'{key}: 计划类别 {sorted(plan.categories)} vs '
                f'DSL {sorted(field.source.expense_categories)}')
    assert not problems, problems


def test_plan_surcharge_fallback_matches_profit_constants():
    """税金及附加计划的子科目回退清单 == _profit.SURCHARGE_SUB_CODES。"""
    plan = plan_for('tax_surcharges')
    assert set(plan.fallback_codes) == set(_profit.SURCHARGE_SUB_CODES)


def test_interest_plan_is_bank_financial_only():
    """利息费用行的计划必须是 bank_financial：把手续费全额算进来会虚构金额。"""
    plan = plan_for('interest_net_expense')
    assert plan is not None
    assert plan.kind == 'bank_financial'


def test_no_parallel_simple_sources_table_in_trace():
    """下钻模块不许再持有「取数键 → 科目」的平行表。

    #347 时这份表叫 IS_SIMPLE_SOURCES / IS_EXPENSE_DETAILS；删掉之后科目与方向
    只从 DSL 编译。这里直接扫模块属性，任何人重新引入同名或同形声明都会红。
    """
    from services import report_trace

    for name in ('IS_SIMPLE_SOURCES', 'IS_EXPENSE_DETAILS', 'IS_SURCHARGE_SUB_CODES'):
        assert not hasattr(report_trace, name), (
            f'services.report_trace 又出现了平行声明 {name}；科目与方向只能从 DSL 编译')
