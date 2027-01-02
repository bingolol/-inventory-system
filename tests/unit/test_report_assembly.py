"""#222 装配口脱库单测：字典喂料断言组成项与等式、coverage/unexplained 语义、
组成项字段集合锁、行次分派与行次表同源（含破坏自检）。

本文件不建数据库：装配口只吃 DictFactSource 造的事实包，
与生产 SnapshotFactSource 走同一个入口 load(FactRequest) -> FactBundle。
"""
from decimal import Decimal

import pytest

from knowledge import report_rows
from services import report_assembly
from services.report_assembly import (
    AmlLine, CashFlowFacts,
    DictFactSource, FlowEntry, NonOperatingEntry, OpeningFacts, TaxPayableFacts,
    assemble_trace_components, resolve_coverage_status, resolve_special_assembly,
    special_assembly_conflicts, trace_balance,
)
from services.report_facts import plan_request
from helpers import assert_trace_equation, assert_component_field_set
from utils import _d

REPORT = {'period_start': '2026-09-01', 'period_end': '2026-09-30', 'periods': {}}


def _line(aml_id, account_code, *, account_name='测试科目', debit='0', credit='0',
          account_type=None, move_id=11, move_date='2026-09-10', move_name='测试凭证',
          source_type=None):
    return AmlLine(id=aml_id, debit=Decimal(debit), credit=Decimal(credit),
                   account_code=account_code, account_name=account_name,
                   account_type=account_type, move_id=move_id, move_date=move_date,
                   move_name=move_name, source_type=source_type, source_id=None)


def _assemble(statement, line_no, source, row_amount=None, column=None):
    """从字典原料跑三表共用的装配口：适配器按计划取数，装配只吃事实包。"""
    row = {'line_no': line_no}
    column = column or 'end_amount'
    request = plan_request(REPORT, statement, row, column, None, None)
    facts = source.load(request)
    return assemble_trace_components(
        facts, REPORT, statement, row, column, None, None, row_amount)


_assert_equation = assert_trace_equation
_assert_field_set = assert_component_field_set


# ═══════════════════════════════════════════════════════════
# 不建数据库的装配用例：喂字典，断言组成项与等式
# ═══════════════════════════════════════════════════════════

def test_income_statement_revenue_assembles_from_dicts():
    source = DictFactSource(
        lines_by_id={1: _line(1, '6001', account_name='主营业务收入', credit='10000')},
        pnl_amounts={'revenue': {1: Decimal('10000.00')}},
    )
    components = _assemble('income_statement', 1, source, Decimal('10000.00'), 'cumulative_amount')
    assert [item['account_code'] for item in components] == ['6001']
    assert components[0]['amount'] == '10000.00'
    assert components[0]['sources'][0]['source_type'] == 'account_move'
    assert components[0]['sources'][0]['note'] == '测试凭证'
    difference, coverage = _assert_equation(Decimal('10000.00'), components)
    assert difference == 0 and coverage == 'complete'
    _assert_field_set(components)


def test_income_statement_short_components_expose_unexplained_balance():
    """组成项短缺时差额单列，覆盖率 partial，不自动凑平。"""
    source = DictFactSource(
        lines_by_id={1: _line(1, '6001', account_name='主营业务收入', credit='60')},
        pnl_amounts={'revenue': {1: Decimal('60.00')}},
    )
    components = _assemble('income_statement', 1, source, Decimal('100.00'), 'cumulative_amount')
    difference, coverage = _assert_equation(Decimal('100.00'), components)
    assert difference == Decimal('40.00')
    assert coverage == 'partial'


def test_income_statement_composite_line_applies_profit_signs():
    """净利润行的成本费用按利润口径转负，收入保持正号。"""
    source = DictFactSource(
        lines_by_id={1: _line(1, '6001', account_name='主营业务收入', credit='10000'),
                     2: _line(2, '6401', account_name='主营业务成本', debit='3000')},
        pnl_amounts={'revenue': {1: Decimal('10000.00')},
                     'cost_of_goods_sold': {2: Decimal('3000.00')}},
    )
    components = _assemble('income_statement', 32, source, Decimal('7000.00'), 'cumulative_amount')
    amounts = {item['account_code']: _d(item['amount']) for item in components}
    assert amounts == {'6001': Decimal('10000.00'), '6401': Decimal('-3000.00')}
    difference, coverage = _assert_equation(Decimal('7000.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_balance_sheet_other_payable_groups_by_source():
    source = DictFactSource(
        other_payable_lines=[
            _line(1, '2241', credit='150', move_name='房租凭证', source_type='expense'),
            _line(2, '2241', credit='50', move_name='水电凭证', source_type='expense'),
        ],
    )
    components = _assemble('balance_sheet', 39, source, Decimal('200.00'))
    assert [item['label'] for item in components] == ['测试科目（expense）']
    assert components[0]['amount'] == '200.00'
    assert [source['note'] for source in components[0]['sources']] == ['房租凭证', '水电凭证']
    difference, coverage = _assert_equation(Decimal('200.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_balance_sheet_retained_keeps_opening_and_year_moves():
    source = DictFactSource(
        opening_facts={'retained_earnings_l1': OpeningFacts(
            amount=Decimal('113.00'), date='2026-01-01', ref_id=7)},
        retained_year_lines=[
            _line(2, '4104', credit='113', source_type='opening_balance', move_id=17),
            _line(3, '4103', credit='6650'),
        ],
    )
    components = _assemble('balance_sheet', 51, source, Decimal('6763.00'))
    assert [item['account_code'] for item in components] == ['4104', '4103']
    assert components[0]['sources'][0]['source_type'] == 'account_move'
    assert str(components[0]['sources'][0]['source_id']) == '17'
    difference, coverage = _assert_equation(Decimal('6763.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_balance_sheet_inventory_falls_back_to_stock_then_opening():
    """无凭证行时回退库存流水；仍为空挂期初存货，不虚构逐笔来源。"""
    stock_source = DictFactSource(
        stock_facts=[report_assembly.StockFact(product_id=7, quantity=Decimal('2'),
                                               value=Decimal('50'), product_source_verified=True)],
        opening_facts={'inventory_value_l1': OpeningFacts(
            amount=Decimal('113.00'), date='2026-01-01', ref_id=7)},
    )
    components = _assemble('balance_sheet', 9, stock_source, Decimal('50.00'))
    assert [item['label'] for item in components] == ['库存商品 #7']
    assert components[0]['sources'][0]['source_type'] == 'product'

    opening_only = DictFactSource(
        opening_facts={'inventory_value_l1': OpeningFacts(
            amount=Decimal('113.00'), date='2026-01-01', ref_id=7)},
    )
    components = _assemble('balance_sheet', 9, opening_only, Decimal('113.00'))
    assert [item['label'] for item in components] == ['期初存货']
    assert components[0]['sources'][0]['source_type'] == 'opening_balance'
    _assert_field_set(components)
    difference, coverage = _assert_equation(Decimal('113.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_inventory_components_keep_amount_but_require_proven_product_source():
    from source_ref import collect_source_gaps
    source = DictFactSource(stock_facts=[
        report_assembly.StockFact(product_id=7, quantity=Decimal('2'), value=Decimal('50'),
                                  product_source_verified=True),
        report_assembly.StockFact(product_id=99, quantity=Decimal('1'), value=Decimal('30'),
                                  product_source_verified=False),
    ])
    components = _assemble('balance_sheet', 9, source, Decimal('80.00'))
    assert sum(Decimal(item['amount']) for item in components) == Decimal('80.00')
    assert components[0]['sources'][0]['source_id'] == '7'
    unknown = components[1]
    assert unknown['amount'] == '30.00' and unknown['sources'] == []
    assert '#99' not in unknown['label']
    assert unknown['source_gap']['code'] == 'unresolvable_source'
    assert any(item['code'] == 'unresolvable_source' for item in collect_source_gaps(components))


def test_balance_sheet_tax_payable_drops_zero_vat_net():
    """增值税销项与进项净额抵消为 0 时不列增值税组，附加税照常分组。"""
    source = DictFactSource(
        tax_payable_facts=TaxPayableFacts(
            vat_credit_lines=(_line(1, '222107', credit='100'),),
            vat_debit_lines=(_line(2, '222104', debit='100'),),
            surcharge_lines=(_line(3, '222110', credit='50'),),
            income_tax_lines=()),
    )
    components = _assemble('balance_sheet', 36, source, Decimal('50.00'))
    assert [item['account_code'] for item in components] == ['222110']
    difference, coverage = _assert_equation(Decimal('50.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_income_statement_non_operating_groups_by_account():
    source = DictFactSource(
        non_operating_entries=[
            {'code': '6711', 'amount': '80', 'move_id': 21, 'move_name': '滞纳金凭证',
             'move_date': '2026-09-05', 'status': NonOperatingEntry.CLASSIFIED},
            {'code': '6701', 'amount': '20', 'move_id': 22, 'move_name': '其他支出凭证',
             'move_date': '2026-09-06'},
        ],
    )
    components = _assemble('income_statement', 24, source, Decimal('100.00'), 'cumulative_amount')
    labels = {item['account_code']: item['label'] for item in components}
    assert labels == {'6711': '营业外支出—税收滞纳金', '6701': '营业外支出—其他'}
    difference, coverage = _assert_equation(Decimal('100.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_income_statement_tax_late_fee_groups_advance_and_unclassified():
    source = DictFactSource(
        non_operating_entries=[
            {'code': '6711', 'amount': '80', 'move_id': 21, 'move_name': '滞纳金凭证',
             'move_date': '2026-09-05', 'advance_id': 3, 'advance_no': 'ADV-3',
             'advancer_name': '张三', 'advance_description': '税局滞纳金'},
            {'code': '6711', 'amount': '20', 'move_id': 22, 'move_name': '来源不明凭证',
             'move_date': '2026-09-06', 'status': NonOperatingEntry.UNCLASSIFIED,
             'reason': '没有可识别的垫付或来源'},
        ],
    )
    components = _assemble('income_statement', 29, source, Decimal('100.00'), 'cumulative_amount')
    by_label = {item['label']: item for item in components}
    assert set(by_label) == {'个人垫付 ADV-3（张三）', '税收滞纳金来源待确认'}
    advance = by_label['个人垫付 ADV-3（张三）']
    assert [source['source_type'] for source in advance['sources']] == \
        ['account_move', 'personal_advance']
    pending = by_label['税收滞纳金来源待确认']
    assert pending['note'] == '没有可识别的垫付或来源'
    difference, coverage = _assert_equation(Decimal('100.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_cash_flow_line_assembles_from_flow_entries():
    source = DictFactSource(cf_facts=CashFlowFacts(
        opening_balance=Decimal('0'),
        flow_entries=(FlowEntry(
            code='CF01', kind='bank_txn',
            ref_payload={'source_type': 'bank_entry', 'source_id': '5'},
            txn_type='inflow', amount=Decimal('300'),
            date='2026-09-12', description='虚构销售收款'),),
    ))
    components = _assemble('cash_flow_statement', 1, source, Decimal('300.00'), 'period_amount')
    assert [item['label'] for item in components] == ['银行流水']
    assert components[0]['amount'] == '300.00'
    assert components[0]['sources'][0]['source_type'] == 'bank_entry'
    assert components[0]['account_code'] == ''
    difference, coverage = _assert_equation(Decimal('300.00'), components)
    assert difference == 0 and coverage == 'complete'


def test_cash_flow_outflow_keeps_negative_amount_and_opening_gap():
    """流出项目按负数列示；期初现金余额单列并落来源缺口。"""
    source = DictFactSource(cf_facts=CashFlowFacts(
        opening_balance=Decimal('1000'),
        flow_entries=(FlowEntry(
            code='CF03', kind='cash_txn',
            ref_payload={'source_type': 'cash_flow', 'source_id': '9'},
            txn_type='outflow', amount=Decimal('120'),
            date='2026-09-13', description='购材料付现'),),
    ))
    components = _assemble('cash_flow_statement', 3, source, Decimal('120.00'), 'period_amount')
    assert components[0]['amount'] == '120.00'

    opening_row = _assemble('cash_flow_statement', 21, source, Decimal('1000.00'), 'period_amount')
    assert opening_row[0]['label'] == '期初现金余额'
    assert opening_row[0]['sources'] == []
    assert opening_row[0]['source_gap']['code'] == 'unresolvable_source'
    _assert_equation(Decimal('1000.00'), opening_row)
    _assert_field_set(components + opening_row)


def test_assembly_without_any_material_reports_empty_components():
    """字典什么都没喂：组成项为空，等式按整行未解释处理，不虚构金额。"""
    components = _assemble('income_statement', 1, DictFactSource(),
                           Decimal('100.00'), 'cumulative_amount')
    assert components == []
    difference, coverage = _assert_equation(Decimal('100.00'), components)
    assert difference == Decimal('100.00') and coverage == 'unknown'


# ═══════════════════════════════════════════════════════════
# coverage 与 unexplained_balance 语义
# ═══════════════════════════════════════════════════════════

def test_coverage_and_unexplained_semantics():
    component = {'label': '测试组成项', 'amount': '60.00', 'period': None,
                 'account_code': '6001', 'rule_ids': [], 'sources': [], 'note': ''}

    # 没有组成项：整行金额都是未解释来源，coverage 是 unknown 不是 partial
    difference, coverage = trace_balance(Decimal('100.00'), [])
    assert difference == Decimal('100.00') and coverage == 'unknown'

    # 行金额未知：差额与覆盖都未知，不当作 0
    difference, coverage = trace_balance(None, [])
    assert difference is None and coverage == 'unknown'

    # 组成项与金额齐平：差额 0 → complete
    difference, coverage = trace_balance(Decimal('100.00'), [dict(component, amount='100.00')])
    assert difference == 0 and coverage == 'complete'

    # 组成项短缺：差额如实暴露为 partial
    difference, coverage = trace_balance(Decimal('100.00'), [component])
    assert difference == Decimal('40.00') and coverage == 'partial'

    # 组成项金额本身缺失：不计入合计也不当作 0 凑平
    difference, coverage = trace_balance(Decimal('100.00'), [dict(component, amount=None)])
    assert difference == Decimal('100.00') and coverage == 'partial'

    # resolve_coverage_status 与 trace_balance 口径一致
    assert resolve_coverage_status(Decimal('100.00'), [], Decimal('100.00')) == 'unknown'
    assert resolve_coverage_status(None, [], None) == 'unknown'
    assert resolve_coverage_status(Decimal('100.00'), [{'amount': '100.00'}], Decimal('0')) == 'complete'
    assert resolve_coverage_status(Decimal('100.00'), [{'amount': '60.00'}], Decimal('40.00')) == 'partial'


def test_unexplained_balance_components_and_equation_hold_for_every_dict_case():
    """喂字典的全部装配用例共用一条等式：合计 + 未解释差额 = 行金额。"""
    cases = [
        ('income_statement', 1, Decimal('10000.00'), 'cumulative_amount',
         DictFactSource(lines_by_id={1: _line(1, '6001', credit='10000')},
                         pnl_amounts={'revenue': {1: Decimal('10000.00')}})),
        ('balance_sheet', 39, Decimal('200.00'), 'end_amount',
         DictFactSource(other_payable_lines=[_line(1, '2241', credit='200')])),
        ('cash_flow_statement', 1, Decimal('300.00'), 'period_amount',
         DictFactSource(cf_facts=CashFlowFacts(
             opening_balance=Decimal('0'),
             flow_entries=(FlowEntry(code='CF01', kind='bank_txn',
                                     ref_payload={'source_type': 'bank_entry', 'source_id': '5'},
                                     txn_type='inflow', amount=Decimal('300'),
                                     date='2026-09-12', description='虚构销售收款'),)))),
    ]
    for statement, line_no, row_amount, column, source in cases:
        components = _assemble(statement, line_no, source, row_amount, column)
        assert components, (statement, line_no)
        _assert_equation(row_amount, components)
        _assert_field_set(components)


# ═══════════════════════════════════════════════════════════
# 行次分派与行次表同源（含破坏自检）
# ═══════════════════════════════════════════════════════════

SPECIAL_EXPECTATIONS = {
    ('balance_sheet', 'other_payable'): 'assemble_other_payable',
    ('balance_sheet', 'inventory'): 'assemble_inventory',
    ('balance_sheet', 'tax_payable'): 'assemble_tax_payable',
    ('balance_sheet', 'retained_earnings'): 'assemble_retained',
    ('income_statement', 'revenue'): 'assemble_revenue_invoices',
    ('income_statement', 'cost_of_goods_sold'): 'assemble_cost_vouchers',
    ('income_statement', 'selling_expenses'): 'assemble_expense_categories_selling_expenses',
    ('income_statement', 'administrative_expenses'):
        'assemble_expense_categories_administrative_expenses',
    ('income_statement', 'financial_expenses'): 'assemble_expense_categories_financial_expenses',
    ('income_statement', 'non_operating_expense'): 'assemble_non_operating',
    ('income_statement', 'tax_late_fee'): 'assemble_tax_late_fee',
    ('income_statement', 'income_tax_expense'): 'assemble_income_tax_expense',
}


def _line_of_key(statement, key):
    """行次表里唯一携带该取数键的行；分派同源测试的锚点。"""
    rows = sorted(line_no for (stmt, line_no), keys in report_rows.ROW_KEYS_INDEX.items()
                  if stmt == statement and key in keys)
    assert len(rows) == 1, rows
    return rows[0]


@pytest.mark.parametrize('statement,key,strategy', [
    (statement, key, strategy)
    for (statement, key), strategy in SPECIAL_EXPECTATIONS.items()])
def test_special_dispatch_derives_from_line_table(statement, key, strategy):
    """登记在取数键上的特殊装配，分派由行次表反查：行次在哪，分派就跟到哪。"""
    assembly = resolve_special_assembly(statement, _line_of_key(statement, key))
    assert assembly is not None, (statement, key)
    assert assembly.__name__ == strategy


def test_special_dispatch_falls_back_to_generic_assembly():
    assert resolve_special_assembly('balance_sheet', 4) is None
    # 行 3 税金及附加有取数键但未登记特殊装配，仍走通用路径
    assert resolve_special_assembly('income_statement', 3) is None
    assert resolve_special_assembly('cash_flow_statement', 1) is None


def test_registry_consistent_with_line_table():
    """登记的每个取数键都能在行次表里唯一反查；两边一致时自检清单为空。"""
    assert special_assembly_conflicts() == []


def test_break_check_detects_registry_without_line_table_key(monkeypatch):
    """破坏自检：登记的键从行次表消失（行次表被改）必须红。"""
    drifted = dict(report_rows.ROW_KEYS_INDEX)
    drifted[('balance_sheet', _line_of_key('balance_sheet', 'other_payable'))] = ()
    monkeypatch.setattr(report_rows, 'ROW_KEYS_INDEX', drifted)
    problems = special_assembly_conflicts()
    assert any('other_payable' in item for item in problems), problems


def test_break_check_detects_ambiguous_key_across_lines(monkeypatch):
    """破坏自检：行次表出现两行共用同一登记键时，分派不唯一必须红。"""
    drifted = dict(report_rows.ROW_KEYS_INDEX)
    drifted[('balance_sheet', 33)] = ('other_payable',)
    monkeypatch.setattr(report_rows, 'ROW_KEYS_INDEX', drifted)
    problems = special_assembly_conflicts()
    assert any('不唯一' in item for item in problems), problems


def test_dispatch_follows_line_table_move(monkeypatch):
    """行次表把键挪到另一行后，分派自动跟随，不再依赖写死的行次。"""
    drifted = dict(report_rows.ROW_KEYS_INDEX)
    drifted[('balance_sheet', 33)] = ('other_payable',)
    drifted[('balance_sheet', _line_of_key('balance_sheet', 'other_payable'))] = ()
    monkeypatch.setattr(report_rows, 'ROW_KEYS_INDEX', drifted)
    assert resolve_special_assembly('balance_sheet', 33).__name__ == 'assemble_other_payable'
    assert resolve_special_assembly('balance_sheet', 39) is None
