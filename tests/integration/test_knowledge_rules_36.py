"""#36 知识规则：主应用 API 与申报模板行次/规则映射一致性集成测试。"""
import ast
from pathlib import Path

from knowledge.catalog import load_default_catalog
from knowledge.report_rows import TEMPLATE_EXTRA_KEYS, TEMPLATE_REPORT_ROWS
from knowledge.seed import apply_catalog
from helpers import make_headers
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.definitions.income_statement import INCOME_STATEMENT


def test_knowledge_api_through_main(client, db):
    apply_catalog(db, load_default_catalog())
    db.commit()

    hit = client.get('/api/knowledge/rules/ACC-IS-001')
    assert hit.status_code == 200, hit.text
    assert hit.json()['rule_id'] == 'ACC-IS-001'
    assert hit.json()['status'] == 'active'

    coverage = client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200, coverage.text
    assert coverage.json()['summary']['missing'] == 0
    assert coverage.json()['summary']['active'] == 150

    missing = client.get('/api/knowledge/rules/NO-SUCH-RULE')
    assert missing.status_code == 404
    assert missing.json()['error']['code'] == 'KNOWLEDGE_RULE_NOT_FOUND'


def _template_income_keys():
    """从利润表模板行定义中提取模板直读字段键。"""
    source = Path('backend/crud/finance/cwbb_xqykjzz.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    keys = set()

    def collect(node):
        """收集 AST 节点里的字符串常量。"""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            keys.add(node.value)

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'is_item'):
            continue
        for arg in node.args[2:5]:
            if isinstance(arg, ast.List):
                for element in arg.elts:
                    collect(element)
            else:
                collect(arg)
    return keys


def test_template_rows_match_knowledge_mapping(client):
    response = client.get(
        '/api/financial-reports/cwbb-xqykjzz?report_type=monthly&date=2026-06-30',
        headers=make_headers())
    assert response.status_code == 200, response.text
    report = response.json()

    definition_keys = {
        'balance_sheet': {field.key for field in BALANCE_SHEET},
        'income_statement': {field.key for field in INCOME_STATEMENT},
        'cash_flow_statement': {field.key for field in CASH_FLOW},
    }
    template_keys = _template_income_keys()
    for statement, rows in TEMPLATE_REPORT_ROWS.items():
        actual = [(row['line_no'], row['name']) for row in report[statement]]
        expected = [(line_no, name) for line_no, name, _keys in rows]
        assert actual == expected, statement
        for line_no, name, field_keys in rows:
            for key in field_keys:
                if statement == 'income_statement':
                    assert key in definition_keys[statement] or key in template_keys, (
                        statement, line_no, name, key,
                    )
                else:
                    assert key in definition_keys[statement], (
                        statement, line_no, name, key,
                    )
    for (statement, line_no), keys in TEMPLATE_EXTRA_KEYS.items():
        assert statement == 'income_statement', (statement, line_no)
        for key in keys:
            assert key in template_keys, (statement, line_no, key)


def test_old_single_table_is_preserved_as_legacy():
    from sqlalchemy import create_engine, inspect, text
    import models  # noqa: F401
    import models_finance  # noqa: F401
    import models_knowledge  # noqa: F401
    from database import Base
    from migrations import knowledge_rules_v2

    engine = create_engine('sqlite:///:memory:')
    with engine.connect() as conn:
        conn.execute(text(
            'CREATE TABLE knowledge_rules (id INTEGER PRIMARY KEY, rule_id TEXT)'))
        conn.execute(text("INSERT INTO knowledge_rules (rule_id) VALUES ('KR-OLD-1')"))
        conn.commit()
    knowledge_rules_v2.run(engine, Base)
    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    legacy = [name for name in inspector.get_table_names()
              if name.startswith('knowledge_rules_legacy_')]
    assert len(legacy) == 1
    columns = {column['name'] for column in inspector.get_columns('knowledge_rules')}
    assert 'domain' in columns
    with engine.connect() as conn:
        assert conn.execute(text(f'SELECT rule_id FROM {legacy[0]}')).scalar() == 'KR-OLD-1'

def test_four_knowledge_tables_and_unique_constraints():
    from sqlalchemy import UniqueConstraint
    from database import Base

    names = set(Base.metadata.tables)
    assert {'knowledge_rules', 'knowledge_rule_sources',
            'knowledge_rule_links', 'knowledge_rule_gaps'} <= names
    rules = Base.metadata.tables['knowledge_rules']
    unique = [constraint for constraint in rules.constraints
              if isinstance(constraint, UniqueConstraint)]
    assert any({column.name for column in constraint.columns} == {'rule_id', 'version'}
               for constraint in unique)
