"""#36 KnowledgeRule 模型、目录校验与幂等 seed。"""
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import models_knowledge  # noqa: F401  注册 knowledge_rules 表
from database import get_db
from errors import ERROR_STATUS_MAP, BusinessError, ErrorCode
from knowledge.catalog import RULE_CATALOG
from knowledge.coverage import build_coverage, validate_coverage
from knowledge.registry import POLICY_FACT_KEYS
from knowledge.report_rows import TEMPLATE_REPORT_ROWS
from knowledge.seed import seed_rules, validate_db
from knowledge.spec import (
    CATEGORY_ACCOUNT, CATEGORY_REPORT, CATEGORY_TAX, STATUS_ACTIVE, STATUS_GAP,
    CatalogError, RuleSpec, validate_catalog,
)
from models_knowledge import KnowledgeRule
from routers import knowledge_rules as knowledge_router
from services import knowledge_rules as knowledge_service


def _report_spec(**overrides):
    data = dict(
        rule_id='KR-IS-01', category=CATEGORY_REPORT,
        title='利润表第1行 营业收入',
        body='营业收入取 6001 与 6051 的期间贷方净额。',
        applies_to={'report_type': 'income_statement', 'line_no': 1},
        effective_from='2013-01-01',
        source_doc='《小企业会计准则》（财会〔2011〕17号）',
        source_clause='附录 会小企02表 第1行',
    )
    data.update(overrides)
    return RuleSpec(**data)


def _account_spec(**overrides):
    data = dict(
        rule_id='KR-ACC-1402', category=CATEGORY_ACCOUNT,
        title='科目1402 在产品（未配置）',
        body='报表定义引用 1402，但系统科目表尚未配置。',
        applies_to={'account_code': '1402'},
        effective_from='2013-01-01',
        source_doc='系统科目表现状',
        source_clause='backend/finance_integration.py CHART_OF_ACCOUNTS 未包含 1402',
        status=STATUS_GAP,
        gap_reason='科目表未配置，暂无取数来源。',
    )
    data.update(overrides)
    return RuleSpec(**data)


def _tax_spec(**overrides):
    data = dict(
        rule_id='KR-TAX-VAT-001', category=CATEGORY_TAX,
        title='小规模纳税人法定征收率3%',
        body='小规模纳税人法定征收率为 3%。',
        applies_to={'tax_type': 'vat', 'business_scene': 'small_scale'},
        effective_from='2009-01-01',
        source_doc='《增值税暂行条例》',
        source_clause='第十二条',
        policy_fact_keys=['VAT_SMALL_SCALE_SYNDICATED_RATE'],
    )
    data.update(overrides)
    return RuleSpec(**data)


def test_seed_is_idempotent_and_versions_on_change(db):
    specs = [_report_spec(), _account_spec(), _tax_spec()]

    first = seed_rules(db, specs)
    assert first == {'inserted': 3, 'updated': 0, 'unchanged': 0,
                     'deprecated': 0, 'total': 3}
    assert db.query(KnowledgeRule).count() == 3

    second = seed_rules(db, specs)
    assert second == {'inserted': 0, 'updated': 0, 'unchanged': 3,
                      'deprecated': 0, 'total': 3}
    assert db.query(KnowledgeRule).filter_by(rule_id='KR-IS-01').one().version == 1

    changed = [_report_spec(body='营业收入按发货并开票确认，预收款不确认收入。'),
               _account_spec(), _tax_spec()]
    third = seed_rules(db, changed)
    assert third['updated'] == 1
    row = db.query(KnowledgeRule).filter_by(rule_id='KR-IS-01').one()
    assert row.version == 2
    assert '预收款' in row.body

    fourth = seed_rules(db, changed)
    assert fourth['unchanged'] == 3
    assert row.version == 2

    changed_again = [_report_spec(body='营业收入按发货并开票确认，预收款不确认收入；'
                                       '红字发票必须冲减。'),
                     _account_spec(), _tax_spec()]
    fifth = seed_rules(db, changed_again)
    assert fifth['updated'] == 1
    assert row.version == 3


def test_seed_deprecates_rules_removed_from_catalog(db):
    seed_rules(db, [_report_spec(), _account_spec()])
    result = seed_rules(db, [_report_spec()])
    assert result['deprecated'] == 1
    gap = db.query(KnowledgeRule).filter_by(rule_id='KR-ACC-1402').one()
    assert gap.status == 'deprecated'
    listed = knowledge_service.list_rules(db)['items']
    assert all(item['rule_id'] != 'KR-ACC-1402' for item in listed)


@pytest.mark.parametrize('spec, message', [
    (_report_spec(rule_id='KR-BS-99', applies_to={'report_type': 'income_statement', 'line_no': 1}),
     '编号前缀'),
    (_report_spec(source_doc=''), 'source_doc'),
    (_report_spec(source_clause=''), 'source_clause'),
    (_report_spec(effective_from='2026/01/01'), 'effective_from'),
    (_account_spec(status=STATUS_GAP, gap_reason=''), 'gap_reason'),
    (_tax_spec(policy_fact_keys=['NOT_A_FACT']), '未知政策事实键'),
    (_tax_spec(policy_fact_keys=[]), '必须引用政策事实键'),
])
def test_catalog_rejects_invalid_specs(spec, message):
    with pytest.raises(CatalogError, match=message):
        validate_catalog([spec])


def test_catalog_rejects_duplicate_scope_and_title():
    with pytest.raises(CatalogError, match='同一适用范围'):
        validate_catalog([_report_spec(), _report_spec(rule_id='KR-IS-02')])
    with pytest.raises(CatalogError, match='标题重复'):
        validate_catalog([
            _report_spec(),
            _report_spec(rule_id='KR-IS-02',
                         applies_to={'report_type': 'income_statement', 'line_no': 2}),
        ])


def test_validate_db_detects_missing_rules(db):
    specs = validate_catalog([_report_spec()])
    with pytest.raises(CatalogError, match='缺少规则'):
        validate_db(db, specs)


def test_deprecated_rules_with_old_scope_do_not_break_coverage(db):
    seed_rules(db, RULE_CATALOG)
    db.add(KnowledgeRule(
        rule_id='KR-IS-99-OLD', category=CATEGORY_REPORT,
        title='旧规则', body='目录已移除', applies_to={
            'report_type': 'income_statement', 'line_no': 99},
        effective_from='2013-01-01', source_doc='旧来源', source_clause='旧条款',
        status='deprecated',
    ))
    db.flush()
    coverage, problems = validate_coverage(db.query(KnowledgeRule).all())
    assert problems == []
    assert coverage['summary']['missing'] == 0


def test_full_catalog_covers_report_accounts_and_taxes(db):
    result = seed_rules(db, RULE_CATALOG)
    assert result['inserted'] == len(RULE_CATALOG) == 203
    assert result['unchanged'] == 0
    assert seed_rules(db, RULE_CATALOG)['unchanged'] == len(RULE_CATALOG)

    rows = db.query(KnowledgeRule).all()
    coverage, problems = validate_coverage(rows)
    assert problems == []
    assert coverage['reports']['balance_sheet']['active'] == 33
    assert coverage['reports']['balance_sheet']['gaps'] == 20
    assert coverage['reports']['income_statement']['active'] == 24
    assert coverage['reports']['income_statement']['gaps'] == 8
    assert coverage['reports']['cash_flow_statement']['active'] == 22
    assert coverage['accounts']['active'] == 65
    assert coverage['accounts']['gaps'] == 2
    assert coverage['taxes']['active'] == 3
    assert coverage['taxes']['gaps'] == 1
    assert coverage['summary'] == {
        'total': 178, 'active': 147, 'gaps': 31, 'missing': 0, 'conflicts': 0,
    }
    scenes = {item['business_scene']: item for item in coverage['business_scenes']['items']}
    assert {'small_scale', 'general', 'wage'} <= set(scenes)
    assert scenes['wage']['gaps'] == 1


def test_report_rows_only_use_defined_fields_and_template_keys():
    from reports.definitions.balance_sheet import BALANCE_SHEET
    from reports.definitions.cash_flow import CASH_FLOW
    from reports.definitions.income_statement import INCOME_STATEMENT

    definitions = {
        'balance_sheet': {field.key for field in BALANCE_SHEET},
        'income_statement': {field.key for field in INCOME_STATEMENT},
        'cash_flow_statement': {field.key for field in CASH_FLOW},
    }
    for report_type, rows in TEMPLATE_REPORT_ROWS.items():
        for line_no, name, field_keys in rows:
            missing = set(field_keys) - definitions[report_type]
            assert not missing, f'{report_type} 第{line_no}行映射了不存在的字段 {missing}'

    from knowledge.report_rows import TEMPLATE_EXTRA_KEYS
    assert TEMPLATE_EXTRA_KEYS[('income_statement', 7)] == ('resource_tax',)
    assert TEMPLATE_EXTRA_KEYS[('income_statement', 9)] == (
        'property_tax', 'land_use_tax', 'vehicle_vessel_tax', 'stamp_tax')
    assert TEMPLATE_EXTRA_KEYS[('income_statement', 19)] == ('interest_net_expense',)
    coverage = build_coverage(RULE_CATALOG)
    for line_no in (7, 8, 9, 12, 13, 15, 16, 17, 19):
        item = next(item for item in coverage['reports']['income_statement']['items']
                    if item['line_no'] == line_no)
        assert item['status'] == STATUS_ACTIVE, line_no


def test_tax_rules_reference_policy_facts_and_2026_boundary():
    tax_rules = [spec for spec in RULE_CATALOG if spec.category == CATEGORY_TAX]
    active = [spec for spec in tax_rules if spec.status == STATUS_ACTIVE]
    assert active
    for spec in active:
        assert spec.policy_fact_keys, spec.rule_id
        assert set(spec.policy_fact_keys) <= POLICY_FACT_KEYS, spec.rule_id
        assert spec.source_doc and spec.source_clause, spec.rule_id

    by_id = {spec.rule_id: spec for spec in tax_rules}
    assert 'SMALL_SCALE_VAT_POLICY_2023_2025' in by_id['KR-TAX-VAT-002'].policy_fact_keys
    assert 'SMALL_SCALE_VAT_POLICY_2026_2027' in by_id['KR-TAX-VAT-003'].policy_fact_keys
    body_2026 = by_id['KR-TAX-VAT-003'].body
    assert '未达到30万元免征' in body_2026
    assert '正好30万元属于达到起征点' in body_2026
    assert '超过30万元免征' not in body_2026
    for rule_id in ('KR-TAX-VAT-005', 'KR-TAX-VAT-006', 'KR-TAX-VAT-012'):
        assert '所属期' in by_id[rule_id].body, rule_id
    for rule_id in ('KR-TAX-VAT-005', 'KR-TAX-VAT-006'):
        assert '2023—2025' in by_id[rule_id].body, rule_id
        assert '2026—2027' in by_id[rule_id].body, rule_id

    edu = by_id['KR-TAX-SUR-005']
    assert 'EDU_SURCHARGE_QUARTERLY_EXEMPTION' in edu.policy_fact_keys
    assert '含本数' in edu.body
    assert '正好30万元' in edu.body

    iit = by_id['KR-TAX-IIT-001']
    assert iit.status == STATUS_GAP and iit.gap_reason


def test_gap_items_are_explicit():
    coverage = build_coverage(RULE_CATALOG)
    gap_ids = {item['rule_id'] for item in coverage['accounts']['items']
               if item['status'] == STATUS_GAP}
    assert gap_ids == {'KR-ACC-1402', 'KR-ACC-1411'}
    active_account_ids = {item['rule_id'] for item in coverage['accounts']['items']
                          if item['status'] == STATUS_ACTIVE}
    assert {'KR-ACC-222113', 'KR-ACC-640305'} <= active_account_ids
    assert coverage['taxes']['items'][-1]['tax_type'] == 'iit'
    assert coverage['taxes']['items'][-1]['status'] == STATUS_GAP


@pytest.fixture
def knowledge_client(db):
    """只挂知识规则路由与 BusinessError 处理的最小 FastAPI 客户端。"""
    seed_rules(db, RULE_CATALOG)
    app = FastAPI()

    @app.exception_handler(BusinessError)
    def business_error_handler(request, exc):
        return JSONResponse(status_code=ERROR_STATUS_MAP[exc.code], content=exc.to_dict())

    app.include_router(knowledge_router.router, prefix='/api/knowledge-rules')
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client


def _items(response):
    assert response.status_code == 200, response.text
    return response.json()['items']


def test_api_exact_hit_and_gap(knowledge_client):
    hit = knowledge_client.get('/api/knowledge-rules/KR-IS-01')
    assert hit.status_code == 200
    data = hit.json()
    assert data['rule_id'] == 'KR-IS-01'
    assert '营业收入' in data['title']
    assert data['status'] == 'active'
    assert data['source_doc'] and data['source_clause'] and data['body']

    gap = knowledge_client.get('/api/knowledge-rules/KR-TAX-IIT-001')
    assert gap.status_code == 200
    gap_data = gap.json()
    assert gap_data['status'] == 'gap' and gap_data['gap_reason']

    missing = knowledge_client.get('/api/knowledge-rules/KR-NOT-EXIST')
    assert missing.status_code == 404
    assert missing.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_NOT_FOUND.value


def test_api_filters_and_explicit_gap(knowledge_client):
    assert len(_items(knowledge_client.get(
        '/api/knowledge-rules?report_type=income_statement&line_no=1'))) == 1
    assert _items(knowledge_client.get(
        '/api/knowledge-rules?report_type=income_statement&line_no=7'))[0]['status'] == 'active'
    assert _items(knowledge_client.get('/api/knowledge-rules?account_code=222110'))[0]['rule_id'] == \
        'KR-ACC-222110'
    vat_items = _items(knowledge_client.get('/api/knowledge-rules?tax_type=vat'))
    assert len(vat_items) == 14
    assert all(item['applies_to']['tax_type'] == 'vat' for item in vat_items)

    missing_row = knowledge_client.get(
        '/api/knowledge-rules?report_type=income_statement&line_no=5').json()
    assert missing_row['items'][0]['rule_id'] == 'KR-IS-05'
    assert missing_row['items'][0]['status'] == 'gap'
    assert missing_row['items'][0]['gap_reason']

    unknown_row = knowledge_client.get(
        '/api/knowledge-rules?report_type=income_statement&line_no=54').json()
    assert unknown_row['items'] == []
    assert unknown_row['gaps'][0]['status'] == 'missing'
    assert unknown_row['gaps'][0]['gap_reason']

    combined = knowledge_client.get(
        '/api/knowledge-rules?tax_type=vat&business_scene=wage').json()
    assert combined['items'] == []
    assert combined['gaps'][0]['status'] == 'missing'
    iit_scene = knowledge_client.get(
        '/api/knowledge-rules?tax_type=iit&business_scene=wage').json()
    assert iit_scene['items'][0]['rule_id'] == 'KR-TAX-IIT-001'
    assert iit_scene['items'][0]['status'] == 'gap'

    scene_items = _items(knowledge_client.get(
        '/api/knowledge-rules?tax_type=vat&business_scene=small_scale'))
    assert scene_items
    assert all(item['applies_to']['business_scene'] == 'small_scale'
               for item in scene_items)


def test_api_rejects_invalid_filters(knowledge_client):
    bad_report = knowledge_client.get('/api/knowledge-rules?report_type=unknown')
    assert bad_report.status_code == 422
    assert bad_report.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_INVALID.value

    bad_tax = knowledge_client.get('/api/knowledge-rules?tax_type=unknown')
    assert bad_tax.status_code == 422
    bad_code = knowledge_client.get('/api/knowledge-rules?account_code=abc')
    assert bad_code.status_code == 422
    bad_line = knowledge_client.get('/api/knowledge-rules?line_no=abc')
    assert bad_line.status_code == 422
    assert bad_line.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_INVALID.value


def test_api_coverage_and_gaps(knowledge_client):
    coverage = knowledge_client.get('/api/knowledge-rules/coverage').json()
    assert coverage['summary'] == {
        'total': 178, 'active': 147, 'gaps': 31, 'missing': 0, 'conflicts': 0,
    }
    assert coverage['reports']['balance_sheet']['active'] == 33
    assert coverage['reports']['income_statement']['active'] == 24
    assert coverage['accounts']['gaps'] == 2
    assert {item['business_scene'] for item in coverage['business_scenes']['items']} >= {
        'small_scale', 'general', 'wage'}

    gaps = knowledge_client.get('/api/knowledge-rules/gaps').json()
    assert gaps['total'] == 31
    ids = {item.get('rule_id') for item in gaps['items']}
    assert {'KR-TAX-IIT-001', 'KR-ACC-1402', 'KR-ACC-1411'} <= ids


def test_describe_rule_refs_and_source_conflict(db):
    seed_rules(db, RULE_CATALOG)
    refs = knowledge_service.describe_rule_refs(db, ['KR-IS-01'])
    assert refs[0]['id'] == 'KR-IS-01'
    assert refs[0]['status'] == 'active'
    assert '营业收入' in refs[0]['title']
    assert '小企业会计准则' in refs[0]['source']
    assert '2013-01-01' in refs[0]['effective_period']
    assert refs[0]['conditions'] == {}
    assert refs[0]['applies_to'] == {'report_type': 'income_statement', 'line_no': 1}

    gap = knowledge_service.describe_rule_refs(db, ['KR-TAX-IIT-001'])
    assert gap[0]['title'] == '规则待补充'
    assert gap[0]['status'] == 'gap'

    missing = knowledge_service.describe_rule_refs(db, ['KR-NOT-EXIST'])
    assert missing[0]['id'] == 'RULE-PENDING'
    assert missing[0]['requested_ids'] == ['KR-NOT-EXIST']
    assert missing[0]['title'] == '规则待补充'
    assert missing[0]['source_clause'] == ''
    assert knowledge_service.describe_rule_refs(db, [])[0]['id'] == 'RULE-PENDING'

    for suffix, source in (('A', '来源甲'), ('B', '来源乙')):
        db.add(KnowledgeRule(
            rule_id=f'KR-IS-01-CONFLICT-{suffix}',
            category=CATEGORY_REPORT,
            title=f'冲突规则{suffix}',
            body='冲突测试',
            applies_to={'report_type': 'income_statement', 'line_no': 1},
            effective_from='2013-01-01',
            source_doc=source,
            source_clause='同一条款',
            status='active',
        ))
    db.flush()
    with pytest.raises(BusinessError) as excinfo:
        knowledge_service.describe_rule_refs(
            db, ['KR-IS-01-CONFLICT-A', 'KR-IS-01-CONFLICT-B'])
    assert excinfo.value.code == ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT

    # 只引用其中一条也不能绕过同 scope 来源冲突。
    with pytest.raises(BusinessError) as excinfo:
        knowledge_service.describe_rule_refs(db, ['KR-IS-01'])
    assert excinfo.value.code == ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT


def test_api_get_rule_surfaces_source_conflict(db, knowledge_client):
    db.add(KnowledgeRule(
        rule_id='KR-IS-01-CONFLICT-X',
        category=CATEGORY_REPORT,
        title='冲突规则X',
        body='冲突测试',
        applies_to={'report_type': 'income_statement', 'line_no': 1},
        effective_from='2013-01-01',
        source_doc='另一来源',
        source_clause='同一条款',
        status='active',
    ))
    db.flush()
    response = knowledge_client.get('/api/knowledge-rules/KR-IS-01')
    assert response.status_code == 409
    assert response.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT.value


def test_rules_for_trace_degrades_source_conflict(db):
    from services.report_trace import rules_for_trace

    seed_rules(db, RULE_CATALOG)
    db.add(KnowledgeRule(
        rule_id='KR-IS-01-CONFLICT-T',
        category=CATEGORY_REPORT,
        title='冲突规则T',
        body='冲突测试',
        applies_to={'report_type': 'income_statement', 'line_no': 1},
        effective_from='2013-01-01',
        source_doc='另一来源',
        source_clause='同一条款',
        status='active',
    ))
    db.flush()
    rules = rules_for_trace(db, ['KR-IS-01'])
    assert rules[0]['id'] == 'RULE-CONFLICT'
    assert rules[0]['status'] == 'conflict'
    assert 'KR-IS-01' in rules[0]['source']


def test_template_extra_keys_match_generator_calls():
    import ast
    from pathlib import Path
    from knowledge.report_rows import TEMPLATE_EXTRA_KEYS

    path = (Path(__file__).resolve().parents[2]
            / 'backend/crud/finance/cwbb_xqykjzz.py')
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'is_item'):
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        line_no = node.args[0].value
        if not isinstance(line_no, int):
            continue
        keys = set()
        for arg in node.args[2:5]:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    keys.add(sub.value)
        found[line_no] = keys
    for (report_type, line_no), expected in TEMPLATE_EXTRA_KEYS.items():
        assert report_type == 'income_statement'
        assert set(expected) <= found.get(line_no, set()), line_no


def test_api_list_surfaces_source_conflict(db, knowledge_client):
    for suffix, source in (('A', '来源甲'), ('B', '来源乙')):
        db.add(KnowledgeRule(
            rule_id=f'KR-IS-01-CONFLICT-{suffix}',
            category=CATEGORY_REPORT,
            title=f'冲突规则{suffix}',
            body='冲突测试',
            applies_to={'report_type': 'income_statement', 'line_no': 1},
            effective_from='2013-01-01',
            source_doc=source,
            source_clause='同一条款',
            status='active',
        ))
    db.flush()
    response = knowledge_client.get(
        '/api/knowledge-rules?report_type=income_statement&line_no=1')
    assert response.status_code == 409
    assert response.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT.value
