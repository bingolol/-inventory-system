"""来源指针列形状不变量（#211）：一整套列必须同一步调，旧写法不得回流。

只断言结构（列名/类型/宽度是否一致），不断言业务行为：
- 来源引用列一律 `source_type` + 宽度全族一致，配对列 `source_id` 除复合键例外表外一律整型；
- 被消除的三种旧列名（`related_entity_type`/`related_entity_id`/`source_model`）不得再出现在任何模型上；
- 两套「证据来源类型」与「关联/已结清」列明确排除，不参与本不变量。
"""
import pytest
from sqlalchemy import Integer, String

from database import Base

# 单据族：来源指针列参与形状统一
UNIFIED_TABLES = (
    'payments', 'receipts', 'bank_transactions', 'cash_flow_transactions',
    'account_moves', 'stock_moves', 'project_cost_entries',
    'personal_advance_repayment_allocations',
)
# 复合键例外：标识要指向原件文件与报表行次锚，保留字符串（#203 第 11 条）
COMPOSITE_KEY_TABLES = {'report_source_links': 100}
RETIRED_COLUMN_NAMES = ('related_entity_type', 'related_entity_id', 'source_model')


@pytest.fixture(scope='module', autouse=True)
def _models_loaded():
    """确保全部模型注册进 metadata：漏 import 的表会让形状检查静默变空。"""
    import models  # noqa: F401
    import models_bank  # noqa: F401
    import models_facts  # noqa: F401
    import models_finance  # noqa: F401
    import models_knowledge  # noqa: F401
    import models_reporting  # noqa: F401
    import models_tax_evidence  # noqa: F401
    import models_todos  # noqa: F401
    assert len(Base.metadata.tables) > 50, '模型未完整注册，形状检查会空跑'


def _column(table_name, column_name):
    return Base.metadata.tables[table_name].columns[column_name]


def test_retired_pointer_names_are_gone():
    """被消除的旧列名不得再挂在任何模型上。"""
    offenders = [
        f'{table.name}.{column.name}'
        for table in Base.metadata.tables.values()
        for column in table.columns
        if column.name in RETIRED_COLUMN_NAMES
    ]
    assert offenders == [], f'旧指针列名回流：{offenders}'


def test_unified_source_type_width_is_single_value():
    """统一族的 source_type 宽度必须只有一个值，改宽度要整族一起改。"""
    widths = {str(_column(t, 'source_type').type) for t in UNIFIED_TABLES}
    assert len(widths) == 1, f'source_type 宽度出现多种写法：{sorted(widths)}'


def test_source_id_is_integer_except_composite_key_tables():
    """标识默认整型主键；只有报表来源链接表允许字符串复合键，且宽度显式登记。"""
    for table_name in UNIFIED_TABLES:
        col = _column(table_name, 'source_id')
        assert isinstance(col.type, Integer), f'{table_name}.source_id 不是整型：{col.type}'
    for table_name, width in COMPOSITE_KEY_TABLES.items():
        col = _column(table_name, 'source_id')
        assert isinstance(col.type, String), f'{table_name}.source_id 应为字符串复合键'
        assert col.type.length == width, f'{table_name}.source_id 宽度漂了：{col.type.length}'


def test_source_type_columns_carry_pairing_semantics():
    """统一族与例外表的来源列都要成对存在，且注释写明是来源引用。"""
    for table_name in (*UNIFIED_TABLES, *COMPOSITE_KEY_TABLES):
        table = Base.metadata.tables[table_name]
        assert {'source_type', 'source_id'} <= set(c.name for c in table.columns), \
            f'{table_name} 缺来源引用配对列'
        comment = table.columns['source_type'].comment or ''
        assert '来源' in comment, f'{table_name}.source_type 注释未写明这是来源引用'


def test_excluded_columns_keep_their_own_semantics():
    """排除项必须还是排除项：证据来源只有类型没有配对标识；两张保留表用原名。"""
    for table_name in ('business_fact_records', 'knowledge_rule_sources'):
        columns = {c.name for c in Base.metadata.tables[table_name].columns}
        assert 'source_type' in columns, f'{table_name} 的证据来源类型列被改动了'
        assert 'source_id' not in columns, \
            f'{table_name} 是「证据出自哪份原件」，不该长出来源引用的配对标识'
    for table_name, name in (('invoices', 'related_order_type'),
                             ('personal_advances', 'settled_entity_type')):
        columns = {c.name for c in Base.metadata.tables[table_name].columns}
        assert name in columns, f'{table_name}.{name} 应保留原名（概念不是来源引用）'
        assert 'source_type' not in columns, f'{table_name} 不该被并入来源引用形状'
