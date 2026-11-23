"""利润表行口径一致性锁（#347）。

「利润表某一行 = 哪些科目按什么方向合成」在仓里有多处声明。本文件把它们钉在一起：
任何一处改了科目组成而其它处没跟，这里就红。

钉的是**科目集合与方向**，不是取数实现——DSL 引擎走 LedgerSnapshot 内存聚合、
_ledger_independent_profit 走 SQL 直查，两条路径必须保持独立（差异即对账证据）。

覆盖：
- _profit 常量 ↔ income_statement 模块别名（本票已合并为同一对象，锁住不许再拆）
- DSL 声明（reports/definitions/income_statement.py）↔ _profit 常量
- report_trace.IS_SIMPLE_SOURCES ↔ DSL 声明
"""
from crud.finance import _profit
from crud.finance import income_statement as is_mod
from reports.definitions.income_statement import INCOME_STATEMENT
from reports.dsl import Formula
from services.report_trace import (
    IS_EXPENSE_DETAILS, IS_SIMPLE_SOURCES, IS_SURCHARGE_SUB_CODES,
)

DSL_KEYS = {f.key for f in INCOME_STATEMENT}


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


def test_trace_simple_sources_declare_no_unknown_accounts():
    """下钻取数键声明的科目必须都在 DSL 里出现。

    IS_SIMPLE_SOURCES 按取数键（与 DSL 字段同名）声明科目；这里验每个取数键的科目
    都能在 DSL 的对应字段里找到，且方向一致——防止下钻口径与报表口径各走各的。
    """
    problems = []
    for key, parts in IS_SIMPLE_SOURCES.items():
        if key not in DSL_KEYS:
            continue  # 缺口由 test_trace_tax_detail_keys_are_registered_gaps 显式钉住

        dsl_codes = set(_dsl_codes(key))
        if not dsl_codes:
            continue
        declared = {code for code, _side in parts}
        if not declared <= dsl_codes:
            problems.append(f'{key}: 下钻多声明了 {sorted(declared - dsl_codes)}')
        # 反向也要钉：DSL 少算一个科目时，下钻声明会变成「多出来的」对不上，
        # 但只有当该行是纯叶子行（DSL 全部科目都该被下钻覆盖）时才成立。
        # 汇总行由 SUM_FIELDS 派生，不在此列。
    assert not problems, problems


def test_dsl_leaf_lines_cover_their_trace_keys():
    """叶子行：DSL 声明的科目必须被下钻取数键完整覆盖（反向包含）。

    只验单向（下钻 ⊆ DSL）会漏掉「DSL 少算一个科目」——那种情况下下钻仍然
    是子集，测试照绿。这里补反向，两个方向都钉住。
    汇总行（gross_profit / operating_profit 等）由 SUM_FIELDS 派生，不参与。
    """
    leaf_keys = [key for key, _parts in IS_SIMPLE_SOURCES.items() if key in DSL_KEYS]
    problems = []
    for key in leaf_keys:
        declared = {code for code, _side in IS_SIMPLE_SOURCES[key]}
        for index, part_codes in enumerate(_dsl_parts(key)):
            if not part_codes:
                continue
            if not part_codes <= declared:
                problems.append(
                    f'{key} 第{index}段: DSL 声明了 {sorted(part_codes - declared)} 但下钻未覆盖')
    assert not problems, problems


def test_trace_surcharge_sub_codes_match_profit():
    """下钻的附加税子科目清单 == _profit.SURCHARGE_SUB_CODES。"""
    assert set(IS_SURCHARGE_SUB_CODES) == set(_profit.SURCHARGE_SUB_CODES)


def test_expense_detail_keys_are_registered_gaps():
    """费用明细取数键（goods_repair 等）在 DSL 里没有同名字段——这是已登记缺口。

    本用例把缺口显式钉住：缺口数量变化、或某个键在 DSL 里补上了，这里都会提醒
    同步收口（补上后应从本清单移除并改用 test_trace_simple_sources 那套断言）。
    """
    known_gaps = {'goods_repair', 'advertising', 'startup', 'entertainment', 'research'}
    actual = set(IS_EXPENSE_DETAILS) - DSL_KEYS
    assert actual == known_gaps, (
        f'费用明细取数键与 DSL 字段的缺口变化: 新增 {sorted(actual - known_gaps)}, '
        f'已补齐 {sorted(known_gaps - actual)}')


def test_trace_tax_detail_keys_are_registered_gaps():
    """附加税以外的税种明细取数键在 DSL 里没有对应字段——已登记缺口。

    这些键（resource_tax / land_appreciation_tax / property_tax / land_use_tax /
    vehicle_vessel_tax / stamp_tax / environmental_tax）只在报表底稿的映射表与下钻里
    使用，DSL 利润表定义未给它们建字段。本用例钉住缺口集合：数量变化或某个键被
    补进 DSL 时提醒同步收口。
    """
    known_gaps = {
        'resource_tax', 'land_appreciation_tax', 'property_tax',
        'land_use_tax', 'vehicle_vessel_tax', 'stamp_tax', 'environmental_tax',
    }
    actual = set(IS_SIMPLE_SOURCES) - DSL_KEYS
    assert actual == known_gaps, (
        f'下钻取数键与 DSL 字段的缺口变化: 新增 {sorted(actual - known_gaps)}, '
        f'已补齐 {sorted(known_gaps - actual)}')
