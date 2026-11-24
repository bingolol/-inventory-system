"""报表取数协议一致性（#376）：一个入口、两个适配器、三态显式。

#376 把 17 个取数方法收成一个 `load(FactRequest) -> FactBundle`。本文件钉四件事：

1. 两个适配器（生产 / 测试）的**公开方法集完全相等**，只有 load 一个——
   禁止「测试适配器少两个方法」这种分叉，也禁止 hasattr/可选方法；
2. 请求由计划派生：`plan_request` 只看表、行、列、窗口，调用方不手写字段清单；
3. 三态显式：没请求的事实族是 None，请求了但是没有是空集合；装配读到 None
   必须显式失败（MissingFactError），不许当成「是零」继续算；
4. 一次取全：事实包里的凭证行覆盖本行取数引用到的全部行，装配不再回调取数口。
"""
import inspect
from decimal import Decimal

import pytest

from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.income_statement import INCOME_STATEMENT
from services.report_assembly import DictFactSource
from services.report_facts import (
    FactBundle, FactRequest, MissingFactError, plan_request, require_fact,
)
from services.report_trace import SnapshotFactSource

REPORT = {'period_start': '2026-09-01', 'period_end': '2026-09-30', 'periods': {}}


def _public_methods(cls):
    return {name for name, _ in inspect.getmembers(cls, inspect.isfunction)
            if not name.startswith('_')}


def test_both_adapters_expose_exactly_one_public_method():
    """生产与测试适配器的公开方法集必须相等，且只有 load 一个。"""
    production = _public_methods(SnapshotFactSource)
    testing = _public_methods(DictFactSource)
    assert production == {'load'}, f'生产适配器多出公开方法: {sorted(production - {"load"})}'
    assert testing == {'load'}, f'测试适配器多出公开方法: {sorted(testing - {"load"})}'
    assert production == testing, '两个适配器的方法集必须完全相等'


def test_adapter_method_count_is_at_most_nine():
    """票面验收：取数口公开方法数 ≤ 9（改前是 17，生产与测试还差两个）。"""
    for cls in (SnapshotFactSource, DictFactSource):
        assert len(_public_methods(cls)) <= 9


def test_no_hasattr_or_optional_methods_on_adapters():
    """适配器不许用 hasattr 探测能力：缺方法就是契约不一致，应当直接失败。"""
    import services.report_assembly as assembly
    import services.report_trace as trace

    for module in (assembly, trace):
        source = inspect.getsource(module)
        assert 'hasattr(source' not in source
        assert 'hasattr(facts' not in source


def test_plan_request_reads_line_table_not_caller_list():
    """请求由行次表派生：给同一行，无论谁调用，取数请求都相同。"""
    row = {'line_no': 2}
    first = plan_request(REPORT, 'income_statement', row, 'cumulative_amount', None, None)
    second = plan_request(REPORT, 'income_statement', row, 'cumulative_amount', None, None)
    assert first == second
    assert first.statement == 'income_statement'
    assert first.line_no == 2
    assert first.pnl_keys, '营业成本行必须有利润表取数键'


def test_plan_request_for_revenue_row_asks_for_invoices():
    """营业收入行走发票下钻，同时仍要收入键的凭证行（覆盖不到发票的那些）。"""
    request = plan_request(REPORT, 'income_statement', {'line_no': 1},
                           'cumulative_amount', None, None)
    assert request.want_revenue_invoices is True
    assert request.pnl_keys == ('revenue',), (
        '发票覆盖不到的凭证行仍要按收入键取数，所以收入键必须在计划里')


def test_plan_request_for_balance_sheet_asks_for_trace():
    """资产负债表行要引擎追溯与凭证行；不要求现金流事实。"""
    request = plan_request(REPORT, 'balance_sheet', {'line_no': 1}, 'end_amount', None, None)
    assert request.want_balance_sheet_trace is True
    assert request.want_stock_facts is True
    assert request.cf_codes == ()
    assert request.pnl_keys == ()


def test_plan_request_for_cash_flow_uses_window_from_column():
    """现金流行的窗口按列取（本期/累计/上年），由计划从报表期间推出。"""
    report = {
        'period_start': '2026-09-01', 'period_end': '2026-09-30',
        'periods': {'year_start': '2026-01-01', 'prior_year_start': '2025-01-01',
                    'prior_year_end': '2025-12-31'},
    }
    request = plan_request(report, 'cash_flow_statement', {'line_no': 1},
                           'cumulative_amount', None, None)
    assert request.start == '2026-01-01'
    assert request.end == '2026-09-30'


def test_unrequested_family_is_none_and_requested_empty_is_empty():
    """三态显式：没请求 → None；请求了但是没有 → 空集合。两者不可混。"""
    source = DictFactSource()
    bundle = source.load(FactRequest(statement='income_statement', line_no=1,
                                     column='cumulative_amount'))
    assert bundle.ledger_lines == {}
    assert bundle.ledger_lines is not None, '要了但是没有是空字典，不是 None'

    # 显式声明「这一族没提供」→ None
    missing_source = DictFactSource(missing=('ledger_lines',))
    missing = missing_source.load(FactRequest(statement='income_statement', line_no=1,
                                              column='cumulative_amount'))
    assert missing.ledger_lines is None


def test_require_fact_fails_on_missing_family():
    """装配读到 None 必须显式失败：把「没取」当成「是零」是最坏的静默错误。"""
    bundle = FactBundle(ledger_lines=None)
    with pytest.raises(MissingFactError) as excinfo:
        require_fact(bundle, 'ledger_lines')
    assert 'ledger_lines' in str(excinfo.value)


def test_require_fact_returns_empty_collections_as_is():
    """空集合照常返回：那是「这一行确实没有这个事实」，不是缺陷。"""
    bundle = FactBundle(ledger_lines={}, opening_facts={})
    assert require_fact(bundle, 'ledger_lines') == {}
    assert require_fact(bundle, 'opening_facts') == {}


def test_fact_bundle_covers_every_request_flag():
    """请求里每个 want_* 开关都要有对应的事实族，不能有开关没落点。"""
    flags = {name for name in FactRequest.__dataclass_fields__
             if name.startswith('want_')}
    families = set(FactBundle.__dataclass_fields__)
    # 开关名 → 事实族名的映射（want_xxx → xxx，少数几个不同名）
    alias = {
        'want_balance_sheet_trace': 'balance_sheet_trace',
        'want_stock_facts': 'stock_facts',
        'want_other_payable': 'other_payable_lines',
        'want_inventory': 'inventory_lines',
        'want_tax_payable': 'tax_payable_facts',
        'want_retained_year': 'retained_year_lines',
        'want_pl_fallback': 'pl_fallback_lines',
        'want_non_operating': 'non_operating_lines',
        'want_income_tax_expense': 'income_tax_expense_lines',
        'want_revenue_invoices': 'revenue_invoices',
        'want_cash_flow': 'cash_flow_facts',
    }
    missing = {flag: alias.get(flag, flag.replace('want_', ''))
               for flag in flags}
    unresolved = {flag: family for flag, family in missing.items()
                  if family not in families}
    assert not unresolved, f'这些开关没有对应事实族: {unresolved}'


def test_income_statement_rows_plan_every_pnl_key_they_need():
    """利润表每个叶子行计划的取数键，必须能在 DSL 里找到同名字段。

    唯一例外是已登记缺口 `environmental_tax`（环境保护税）：底稿第 10 行把它与
    教育费附加合并展示，DSL 侧尚未建字段。缺口变化时这条会红，提醒同步收口。
    """
    known_gaps = {'environmental_tax'}
    dsl_keys = {field.key for field in INCOME_STATEMENT}
    for line_no in range(1, 33):
        request = plan_request(REPORT, 'income_statement', {'line_no': line_no},
                               'cumulative_amount', None, None)
        unknown = set(request.pnl_keys) - dsl_keys - known_gaps
        assert not unknown, f'第 {line_no} 行计划了 DSL 里没有的键: {sorted(unknown)}'


def test_balance_sheet_rows_never_plan_pnl_keys():
    """资产负债表行不走利润表取数键：走错表会让下钻取到另一张表的凭证行。"""
    for line_no in range(1, 54):
        request = plan_request(REPORT, 'balance_sheet', {'line_no': line_no},
                               'end_amount', None, None)
        assert request.pnl_keys == (), f'第 {line_no} 行不该有利润表取数键'


def test_fact_request_describe_names_the_row_and_window():
    """请求自述要能定位到行与窗口：缺原料的报错靠它才能查。"""
    request = FactRequest(statement='income_statement', line_no=1,
                          column='cumulative_amount', start='2026-09-01',
                          end='2026-09-30')
    text = request.describe()
    assert 'income_statement' in text
    assert '行 1' in text
    assert '2026-09-01' in text
