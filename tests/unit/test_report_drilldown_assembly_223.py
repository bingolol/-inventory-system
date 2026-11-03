"""#223 下钻到发票与费用分类：装配口脱库单测（字典喂料，不建数据库）。

覆盖：收入行每张票一条组成项（条目数=票数）、票面字段独立命名、
红字票负金额与标题标注、多行票「等 N 项」来源为票面行数、
费用行按分类分组且组间不重复、空费用标识落缺口、成本行明确凭证行/结转来源。
"""
from decimal import Decimal

from services.report_assembly import (
    AmlLine, COMPONENT_FIELDS, COMPONENT_OPTIONAL_FIELDS, DictTraceSource,
    InvoiceFact, ExpenseLineFact, assemble_trace_components, trace_balance,
)
from utils import Q2, _d

REPORT = {'period_start': '2026-09-01', 'period_end': '2026-09-30', 'periods': {}}


def _line(aml_id, account_code, *, account_name='测试科目', debit='0', credit='0',
          account_type=None, move_id=11, move_date='2026-09-10', move_name='测试凭证',
          source_type=None, source_id=None):
    return AmlLine(id=aml_id, debit=Decimal(debit), credit=Decimal(credit),
                   account_code=account_code, account_name=account_name,
                   account_type=account_type, move_id=move_id, move_date=move_date,
                   move_name=move_name, source_type=source_type, source_id=source_id)


def _invoice_fact(invoice_id, invoice_no, *, amount_without_tax='100', tax='1',
                  role='buyer', covered=(1,), is_red=False, item_count=1,
                  first_item_name='虚构备件', counterparty='南山公司',
                  invoice_type='special'):
    sign = '-' if is_red else ''
    return InvoiceFact(
        invoice_id=invoice_id, invoice_no=invoice_no, direction='out',
        invoice_type=invoice_type,
        amount_without_tax=Decimal(f'{sign}{amount_without_tax}'),
        tax_amount=Decimal(f'{sign}{tax}'),
        amount_with_tax=Decimal(f'{sign}{amount_without_tax}') + Decimal(f'{sign}{tax}'),
        tax_rate='0.01', issue_date='2026-09-05', business_date='2026-09-04',
        counterparty_name=counterparty, counterparty_role=role,
        counterparty_master_name='南山有限公司' if role == 'buyer' else None,
        is_red=is_red,
        change_type='return' if is_red else None,
        change_date='2026-09-20' if is_red else None,
        booked_date='2026-09-21' if is_red else None,
        first_item_name=first_item_name, first_item_quantity='2',
        first_item_unit_price='50.00', item_count=item_count,
        covered_aml_ids=tuple(covered),
    )


def _assemble(statement, line_no, source, row_amount=None, column=None):
    row = {'line_no': line_no}
    return assemble_trace_components(
        source, REPORT, statement, row, column or 'end_amount', None, None, row_amount)


def _assert_equation(row_amount, components):
    difference, coverage = trace_balance(row_amount, components)
    total = sum((_d(item['amount']) for item in components), Decimal('0'))
    if row_amount is None:
        assert difference is None
    else:
        assert (total + difference).quantize(Q2) == _d(row_amount).quantize(Q2)
    return difference, coverage


def _assert_field_set(components):
    for item in components:
        assert COMPONENT_FIELDS <= set(item), item
        assert set(item) <= COMPONENT_FIELDS | COMPONENT_OPTIONAL_FIELDS, item


# ═══════════════════════════════════════════════════════════
# 收入行：每张发票一条，条目数与发票台账一致
# ═══════════════════════════════════════════════════════════

def test_revenue_row_lists_one_component_per_invoice():
    """两张票 + 一条未关联凭证行：2 条发票条目 + 1 条凭证条目，等式成立。"""
    source = DictTraceSource(
        lines_by_id={
            1: _line(1, '6001', account_name='主营业务收入', credit='100'),
            2: _line(2, '6001', account_name='主营业务收入', credit='200'),
            3: _line(3, '6001', account_name='主营业务收入', credit='50',
                     source_type='bank_entry', source_id=9),
        },
        pnl_amounts={'revenue': {1: Decimal('100.00'), 2: Decimal('200.00'),
                                 3: Decimal('50.00')}},
        revenue_invoice_facts=[
            _invoice_fact(101, 'INV-A', amount_without_tax='100', tax='1', covered=(1, 2)),
            _invoice_fact(102, 'INV-B', amount_without_tax='200', tax='2', covered=(1, 2)),
        ],
    )
    components = _assemble('income_statement', 1, source, Decimal('350.00'),
                           'cumulative_amount')
    invoices = [item for item in components if item['sources'][0]['source_type'] == 'invoice']
    vouchers = [item for item in components if item['sources'][0]['source_type'] != 'invoice']
    assert len(invoices) == 2, components
    assert [item['label'] for item in invoices] == [
        '发票 INV-A（南山公司）', '发票 INV-B（南山公司）']
    assert [item['amount'] for item in invoices] == ['100.00', '200.00']
    assert len(vouchers) == 1 and vouchers[0]['amount'] == '50.00'
    assert vouchers[0]['note'] == '未关联到发票的凭证行'
    difference, coverage = _assert_equation(Decimal('350.00'), components)
    assert difference == 0 and coverage == 'complete'
    _assert_field_set(components)


def test_invoice_component_fields_are_independently_named():
    """票面字段逐项独立命名，不拼成一句中文文案。"""
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6001', credit='100')},
        pnl_amounts={'revenue': {1: Decimal('100.00')}},
        revenue_invoice_facts=[
            _invoice_fact(101, 'INV-A', amount_without_tax='100', tax='1',
                          item_count=2, first_item_name=' fictional 备件'),
        ],
    )
    components = _assemble('income_statement', 1, source, Decimal('100.00'))
    ref = components[0]['sources'][0]
    for field in ('invoice_no', 'invoice_type', 'direction', 'counterparty_name',
                  'counterparty_role', 'counterparty_master_name',
                  'amount_without_tax', 'tax_amount', 'tax_rate', 'issue_date',
                  'business_date', 'item_count', 'first_item_name',
                  'first_item_quantity', 'first_item_unit_price', 'is_red',
                  'change_type', 'change_date', 'booked_date'):
        assert field in ref, field
    assert ref['source_type'] == 'invoice' and ref['source_id'] == '101'
    assert ref['counterparty_role'] == 'buyer'
    assert ref['amount_without_tax'] == '100.00'
    assert ref['tax_amount'] == '1.00'
    assert ref['amount'] == '101.00'
    assert components[0]['amount'] == '100.00'
    assert ref['item_count'] == 2
    assert components[0]['note'] == ' fictional 备件 × 2 等 2 项'


def test_red_invoice_keeps_negative_amount_and_marked_label():
    """红字票金额保持票面负号，标题标注红冲并带红字三字段。"""
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6001', credit='100')},
        pnl_amounts={'revenue': {1: Decimal('100.00')}},
        revenue_invoice_facts=[
            _invoice_fact(101, 'INV-A', amount_without_tax='100', tax='1',
                          is_red=True, covered=(1,)),
        ],
    )
    components = _assemble('income_statement', 1, source, Decimal('100.00'))
    assert components[0]['label'].startswith('【红冲】')
    assert components[0]['amount'] == '-100.00'
    ref = components[0]['sources'][0]
    assert ref['is_red'] is True and ref['change_type'] == 'return'
    assert ref['change_date'] == '2026-09-20' and ref['booked_date'] == '2026-09-21'
    _assert_equation(Decimal('100.00'), components)


def test_revenue_row_without_invoice_facts_falls_back_to_vouchers():
    """没有发票原料时退回凭证行分组，与通用装配等价。"""
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6001', account_name='主营业务收入', credit='10000')},
        pnl_amounts={'revenue': {1: Decimal('10000.00')}},
    )
    components = _assemble('income_statement', 1, source, Decimal('10000.00'),
                           'cumulative_amount')
    assert [item['account_code'] for item in components] == ['6001']
    assert components[0]['amount'] == '10000.00'
    assert components[0]['sources'][0]['source_type'] == 'account_move'
    _assert_equation(Decimal('10000.00'), components)


# ═══════════════════════════════════════════════════════════
# 费用行：按 Expense.category 分组，组间不重复计入
# ═══════════════════════════════════════════════════════════

def _expense_fact(aml_id, amount, *, category=None, expense_id=None,
                  source_type='expense', source_id=None, move_id=21,
                  invoices=()):
    return ExpenseLineFact(
        aml=_line(aml_id, '6602', account_name='管理费用', debit=str(amount),
                  move_id=move_id, source_type=source_type, source_id=source_id),
        amount=Decimal(str(amount)), expense_id=expense_id, category=category,
        expense_description='费用描述', invoices=invoices)


def test_expense_row_groups_by_category_without_double_counting():
    """房租/水电两组加一条无费用单凭证行；每条凭证行只进一组，合计等于行金额。"""
    purchase_invoice = _invoice_fact(
        301, 'INV-IN', amount_without_tax='80', tax='0.8', role='seller',
        counterparty='供电局', invoice_type='ordinary')
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6602', debit='100', source_type='expense', source_id=11),
                     2: _line(2, '6602', debit='80', source_type='expense', source_id=12),
                     3: _line(3, '6602', debit='20', source_type='bank_entry', source_id=9)},
        pnl_amounts={'administrative_expenses': {
            1: Decimal('100.00'), 2: Decimal('80.00'), 3: Decimal('20.00')}},
        expense_line_facts={'administrative_expenses': [
            _expense_fact(1, '100', category='房租', expense_id=11),
            _expense_fact(2, '80', category='水电', expense_id=12,
                          invoices=[purchase_invoice]),
            _expense_fact(3, '20', source_type='bank_entry', source_id=9),
        ]},
    )
    components = _assemble('income_statement', 14, source, Decimal('200.00'))
    by_label = {item['label']: item for item in components}
    assert set(by_label) == {'房租', '水电', '未挂费用单（凭证行）'}
    assert by_label['房租']['amount'] == '100.00'
    assert by_label['水电']['amount'] == '80.00'
    assert by_label['未挂费用单（凭证行）']['amount'] == '20.00'
    refs = by_label['水电']['sources']
    invoice_refs = [ref for ref in refs if ref['source_type'] == 'invoice']
    assert len(invoice_refs) == 1
    assert invoice_refs[0]['counterparty_role'] == 'seller'
    assert invoice_refs[0]['counterparty_name'] == '供电局'
    total = sum((_d(item['amount']) for item in components), Decimal('0'))
    assert total == Decimal('200.00')
    difference, coverage = _assert_equation(Decimal('200.00'), components)
    assert difference == 0 and coverage == 'complete'
    _assert_field_set(components)


def test_expense_row_flags_voucher_line_without_expense_identity():
    """费用来源凭证行缺费用单标识：落显式缺口，不发假链接。"""
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6602', debit='30', source_type='expense', source_id=None)},
        pnl_amounts={'administrative_expenses': {1: Decimal('30.00')}},
        expense_line_facts={'administrative_expenses': [
            _expense_fact(1, '30', source_type='expense', source_id=None),
        ]},
    )
    components = _assemble('income_statement', 14, source, Decimal('30.00'))
    assert components[0]['label'] == '未挂费用单（凭证行）'
    assert components[0]['source_gap']['code'] == 'unresolvable_source'
    _assert_equation(Decimal('30.00'), components)


# ═══════════════════════════════════════════════════════════
# 营业成本行：明确凭证行/结转来源，不假装已拆构成
# ═══════════════════════════════════════════════════════════

def test_cost_row_states_voucher_carried_forward_source():
    source = DictTraceSource(
        lines_by_id={1: _line(1, '6401', account_name='主营业务成本', debit='3000')},
        pnl_amounts={'cost_of_goods_sold': {1: Decimal('3000.00')}},
    )
    components = _assemble('income_statement', 2, source, Decimal('3000.00'))
    assert components[0]['account_code'] == '6401'
    assert '凭证行/结转来源' in components[0]['note']
    assert '材料与人工' in components[0]['note']
    _assert_equation(Decimal('3000.00'), components)
    _assert_field_set(components)
