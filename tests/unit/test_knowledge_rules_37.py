"""#37/T7 学习卡字段、规则库检索与版本治理验收。"""
from dataclasses import replace
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

import models  # noqa: F401
import models_finance  # noqa: F401
import models_reporting  # noqa: F401
from database import Base, get_db
from errors import ERROR_STATUS_MAP, BusinessError
from knowledge.catalog import load_default_catalog
from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import LEARNING_CARD_FIELDS, Catalog, CatalogError, validate_rule
from migrations import auto_migrate
from models_knowledge import (
    KnowledgeRule, KnowledgeRuleLink, KnowledgeRuleSource,
)
from models_reporting import ReportExplanationDraft, ReportVersion
from routers import knowledge_rules as knowledge_router
from services import knowledge_rules as knowledge_service
from services.report_contract import anchor_key
from services.report_identity import report_fingerprint
from services.report_trace import build_number_trace
from services.report_versions import current_report
from tests.factories import ensure_default_account

SAMPLE_RULE_IDS = {
    'ACC-BS-009', 'ACC-BS-036', 'ACC-BS-039', 'ACC-BS-051', 'ACC-IS-031',
}
SCENE_RULE_IDS = {
    'ACC-TS-001', 'ACC-TS-002', 'ACC-TS-003', 'ACC-TS-004',
    'ACC-TS-005', 'ACC-TS-006', 'ACC-TS-007', 'ACC-TS-008',
    'ACC-TS-009', 'ACC-TS-010', 'ACC-TS-011', 'ACC-TS-012',
    'ACC-TS-013', 'ACC-TS-014', 'ACC-TS-015',
}
IS_REPORT_RULE_IDS = {
    'ACC-IS-001', 'ACC-IS-002', 'ACC-IS-003', 'ACC-IS-004', 'ACC-IS-006',
    'ACC-IS-007', 'ACC-IS-008', 'ACC-IS-009', 'ACC-IS-010', 'ACC-IS-011',
    'ACC-IS-012', 'ACC-IS-013', 'ACC-IS-014', 'ACC-IS-015', 'ACC-IS-016',
    'ACC-IS-017', 'ACC-IS-018', 'ACC-IS-019', 'ACC-IS-021', 'ACC-IS-022',
    'ACC-IS-024', 'ACC-IS-030', 'ACC-IS-031', 'ACC-IS-032',
}


@pytest.fixture
def catalog():
    return load_default_catalog()


@pytest.fixture
def seeded(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    return db


@pytest.fixture
def knowledge_client(seeded):
    app = FastAPI()

    @app.exception_handler(BusinessError)
    def business_error_handler(request, exc):
        return JSONResponse(status_code=ERROR_STATUS_MAP[exc.code], content=exc.to_dict())

    app.include_router(knowledge_router.router, prefix='/api/knowledge')
    app.dependency_overrides[get_db] = lambda: seeded
    with TestClient(app) as test_client:
        yield test_client


def test_five_sample_rows_have_structured_learning_cards(catalog):
    """#34 五个样例行、T8-A/T8-B 十五个交易场景与利润表行规则有结构化学习卡；其余规则保持空卡。"""
    cards = {rule.rule_id: rule.learning_card for rule in catalog.rules
             if rule.learning_card}
    assert set(cards) == SAMPLE_RULE_IDS | SCENE_RULE_IDS | IS_REPORT_RULE_IDS
    for rule_id, card in cards.items():
        assert set(card) <= set(LEARNING_CARD_FIELDS), rule_id
        assert {'definition', 'judge_points', 'impact'} <= set(card), rule_id
        assert card['common_errors'], rule_id
        for key, value in card.items():
            if key == 'common_errors':
                assert isinstance(value, list) and all(value), rule_id
            else:
                assert isinstance(value, str) and value.strip(), rule_id


def test_learning_card_shape_is_validated(catalog):
    rule = next(item for item in catalog.rules if item.rule_id == 'ACC-BS-001')

    valid = replace(rule, learning_card={
        'definition': '测试定义',
        'judge_points': '测试判断',
        'common_errors': ['测试错误'],
        'impact': '测试影响',
    })
    validate_rule(valid)

    with pytest.raises(CatalogError, match='未知字段'):
        validate_rule(replace(rule, learning_card={
            'definition': '测试定义', 'unknown': '不允许的字段'}))
    with pytest.raises(CatalogError, match='非空文本'):
        validate_rule(replace(rule, learning_card={'definition': '   '}))
    with pytest.raises(CatalogError, match='不能为空对象'):
        validate_rule(replace(rule, learning_card={}))
    with pytest.raises(CatalogError, match='必须是文本或文本列表'):
        validate_rule(replace(rule, learning_card={'common_errors': []}))
    with pytest.raises(CatalogError, match='不能为空文本'):
        validate_rule(replace(rule, learning_card={'common_errors': '   '}))
    with pytest.raises(CatalogError, match='必须是对象'):
        validate_rule(replace(rule, learning_card=['definition']))


def test_seed_copies_learning_card_and_stays_idempotent(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(rule_id='ACC-BS-039', version=1).one()
    spec = next(item for item in catalog.rules
                if item.rule_id == 'ACC-BS-039' and item.version == 1)
    assert row.learning_card == spec.learning_card
    assert row.learning_card['definition'].startswith('其他应付款取 2241 贷方余额')

    counts = apply_catalog(db, catalog)
    db.commit()
    assert counts['unchanged'] == 196
    assert counts['updated'] == 0
    assert check_catalog(db, catalog) == []


def test_seed_backfills_empty_card_only_and_keeps_existing_card_frozen(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(rule_id='ACC-BS-039', version=1).one()
    row.learning_card = None
    db.flush()

    counts = apply_catalog(db, catalog)
    db.commit()
    assert counts['updated'] == 1
    db.refresh(row)
    assert row.learning_card['judge_points'].startswith('看科目 2241')

    changed = next(item for item in catalog.rules if item.rule_id == 'ACC-BS-039')
    changed_card = {**changed.learning_card, 'definition': '改写后的学习卡'}
    changed_catalog = Catalog(
        rules=[replace(item, learning_card=changed_card)
               if item.key == changed.key else item for item in catalog.rules],
        gaps=catalog.gaps,
    )
    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, changed_catalog)


def test_api_exposes_learning_card_and_searches_card_text(knowledge_client):
    hit = knowledge_client.get('/api/knowledge/rules/ACC-BS-039')
    assert hit.status_code == 200
    card = hit.json()['learning_card']
    assert card['judge_points'].startswith('看科目 2241')
    assert card['impact'].startswith('影响资产负债表第39行')

    other = knowledge_client.get('/api/knowledge/rules/ACC-BS-001')
    assert other.status_code == 200
    assert other.json()['learning_card'] is None

    searched = knowledge_client.get('/api/knowledge/rules', params={'q': '逐明细科目'})
    assert searched.status_code == 200
    assert [item['rule_id'] for item in searched.json()['items']] == ['ACC-BS-036']

    coverage = knowledge_client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200
    gaps = knowledge_client.get('/api/knowledge/gaps')
    assert gaps.status_code == 200
    assert gaps.json()['total'] == coverage.json()['summary']['gaps'] == 34
    assert coverage.json()['summary']['active'] == 165
    assert coverage.json()['summary']['missing'] == 0
    assert coverage.json()['summary']['conflicts'] == 0


@pytest.mark.parametrize('target_type,target_key,expected_rule_id', [
    ('report_line', 'balance_sheet:39', 'ACC-BS-039'),
    ('account', '2241', 'ACC-GL-2241'),
])
def test_search_by_report_line_and_account(seeded, target_type, target_key,
                                           expected_rule_id):
    result = knowledge_service.list_rules(
        seeded, target_type=target_type, target_key=target_key)
    assert result['total'] >= 1
    assert expected_rule_id in {item['rule_id'] for item in result['items']}


def test_search_by_tax_type_and_business_scene(seeded):
    tax = knowledge_service.list_rules(seeded, target_type='tax_type', target_key='vat')
    assert tax['items']
    assert all(any(link['target_type'] == 'tax_type' and link['target_key'] == 'vat'
                   for link in item['links']) for item in tax['items'])
    scene = knowledge_service.list_rules(
        seeded, target_type='business_scene', target_key='small_scale')
    assert scene['items']
    assert all(any(link['target_type'] == 'business_scene'
                   and link['target_key'] == 'small_scale'
                   for link in item['links']) for item in scene['items'])


def test_auto_migrate_adds_nullable_learning_card_to_old_table(db):
    engine = db.get_bind()
    with engine.connect() as conn:
        conn.execute(text('ALTER TABLE knowledge_rules DROP COLUMN learning_card'))
        conn.execute(text(
            'INSERT INTO knowledge_rules (rule_id, version, domain, scope, title, body, '
            'conditions, effective_from, status, verification_status, verification_note, '
            'examples, common_errors, created_at, updated_at) '
            "VALUES ('ACC-OLD-001', 1, 'accounting', 'global', '旧规则', '旧正文', "
            "'{}', '2013-01-01', 'active', 'verified', '', '[]', '[]', "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        ))
        conn.commit()
    assert 'learning_card' not in {
        column['name'] for column in inspect(engine).get_columns('knowledge_rules')}

    auto_migrate.run(engine, Base)

    assert 'learning_card' in {
        column['name'] for column in inspect(engine).get_columns('knowledge_rules')}
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT learning_card FROM knowledge_rules WHERE rule_id = 'ACC-OLD-001'"
        )).scalar() is None


def _add_version_two(db, rule_id: str, new_day: date):
    """把规则 v1 关闭并把 v2 从指定日期起生效，模拟规则改版。"""
    v1 = db.query(KnowledgeRule).filter_by(rule_id=rule_id, version=1).one()
    v1.status = 'superseded'
    v1.effective_to = (new_day - timedelta(days=1)).isoformat()
    v2 = KnowledgeRule(
        rule_id=rule_id, version=2, domain=v1.domain, scope='global',
        title=f'{v1.title}（2027版）',
        body=v1.body + ' 2027 版按新口径解释。',
        conditions=dict(v1.conditions or {}),
        effective_from=new_day.isoformat(), effective_to=None,
        supersedes_id=v1.id, status='active',
        verification_status='verified', verification_note='',
        examples=list(v1.examples or []), common_errors=list(v1.common_errors or []),
        learning_card={'definition': f'{rule_id} 新版学习卡'},
    )
    db.add(v2)
    db.flush()
    for source in list(v1.sources):
        db.add(KnowledgeRuleSource(
            rule_version_id=v2.id, source_type=source.source_type,
            title=source.title, document_no=source.document_no, url=source.url,
            publish_date=source.publish_date, review_date=source.review_date,
            excerpt=source.excerpt, is_primary=bool(source.is_primary),
        ))
    for link in list(v1.links):
        db.add(KnowledgeRuleLink(
            rule_version_id=v2.id, target_type=link.target_type,
            target_key=link.target_key,
        ))
    db.flush()
    return v1, v2


def _save_report_version(db, report: dict, note: str) -> ReportVersion:
    """保存报表快照，供下钻按各自期末解析规则版本。"""
    version = ReportVersion(
        account_id=1, report_type='monthly', reference_date=report['period_end'],
        period_start=report['period_start'], period_end=report['period_end'],
        basis_note=note, snapshot=report,
        snapshot_sha256=report_fingerprint(report),
    )
    db.add(version)
    db.flush()
    return version


def test_new_report_uses_v2_while_history_and_draft_stay_on_v1(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    ensure_default_account(db, account_id=1)
    new_day = date(2027, 1, 1)
    old_end = date(2026, 9, 30)
    new_end = date(2027, 1, 31)
    is_v1, is_v2 = _add_version_two(db, 'ACC-IS-001', new_day)
    bs_v1, bs_v2 = _add_version_two(db, 'ACC-BS-039', new_day)

    old_report = current_report(db, 1, 'monthly', old_end.isoformat())
    new_report = current_report(db, 1, 'monthly', new_end.isoformat())
    old_version = _save_report_version(db, old_report, 'T7 历史报表')
    new_version = _save_report_version(db, new_report, 'T7 当前报表')
    db.add(ReportExplanationDraft(
        account_id=1,
        anchor_key=anchor_key('monthly', old_version.period_start, old_version.period_end),
        version_id=old_version.id,
        target_key='income_statement:1',
        title='历史营业收入解释',
        body_plain='历史草稿只引用编制时生效的规则版本。',
        rule_ids=['ACC-BS-039'],
        status='draft', revision=1,
    ))
    db.flush()

    old_trace = build_number_trace(
        db, 1, statement='income_statement', line='1', version_id=old_version.id)
    new_trace = build_number_trace(
        db, 1, statement='income_statement', line='1', version_id=new_version.id)
    old_rules = {item['id']: item for item in old_trace['rules']}
    new_rules = {item['id']: item for item in new_trace['rules']}
    assert old_rules['ACC-IS-001']['version'] == 1
    assert new_rules['ACC-IS-001']['version'] == 2
    assert '2027版' in new_rules['ACC-IS-001']['title']
    # 历史草稿的 rule_ids 仍解析到编制时生效的 v1，不串到 v2。
    assert old_rules['ACC-BS-039']['version'] == 1
    assert 'ACC-BS-039' not in new_rules

    old_line = build_number_trace(
        db, 1, statement='balance_sheet', line='39', version_id=old_version.id)
    new_line = build_number_trace(
        db, 1, statement='balance_sheet', line='39', version_id=new_version.id)
    assert {item['id']: item for item in old_line['rules']}['ACC-BS-039']['version'] == 1
    assert {item['id']: item for item in new_line['rules']}['ACC-BS-039']['version'] == 2
    assert bs_v1.version == 1 and bs_v2.version == 2
    assert is_v1.version == 1 and is_v2.version == 2
