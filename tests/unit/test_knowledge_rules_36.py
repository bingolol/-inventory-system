"""#36 知识规则：YAML 目录、版本/作用域、覆盖矩阵、API 与 MCP 工具。"""
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import database
from database import get_db
from errors import ERROR_STATUS_MAP, BusinessError, ErrorCode
from knowledge.registry import POLICY_FACT_KEYS
from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import Catalog, CatalogError
from models_knowledge import (
    KnowledgeRule, KnowledgeRuleGap, KnowledgeRuleLink, KnowledgeRuleSource,
)
from routers import knowledge_rules as knowledge_router
from services import knowledge_rules as knowledge_service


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


def test_catalog_counts_and_metadata(catalog):
    assert len(catalog.rules) == 293
    assert len(catalog.gaps) == 32
    assert sum(1 for rule in catalog.rules if rule.domain == 'accounting') == 240
    assert sum(1 for rule in catalog.rules if rule.domain == 'tax') == 53
    assert sum(1 for rule in catalog.rules if rule.status == 'active') == 188
    assert sum(1 for rule in catalog.rules if rule.status == 'superseded') == 104
    assert sum(1 for rule in catalog.rules if rule.status == 'retired') == 1
    assert {rule.rule_id for rule in catalog.rules
            if rule.verification_status == 'pending'} == {
        'TAX-CIT-001', 'TAX-CIT-004', 'TAX-CIT-005'}
    for rule in catalog.rules:
        assert rule.sources
        assert rule.links
        assert len([source for source in rule.sources if source.is_primary]) == 1
        assert rule.rule_id.startswith('ACC-' if rule.domain == 'accounting' else 'TAX-')
    for rule in catalog.rules:
        if rule.domain != 'tax':
            continue
        facts = rule.conditions.get('policy_fact_keys') or []
        assert facts, rule.rule_id
        assert set(facts) <= POLICY_FACT_KEYS, rule.rule_id


@pytest.mark.parametrize(
    "rule_id, old_title, old_to, mid_from, mid_to, new_from, must_in, must_not_in", [
        pytest.param(
            'ACC-GL-6711', '科目6711 资产处置损失', '2026-10-30', '2026-10-31',
            '2026-11-21', '2026-11-22',
            '税收滞纳金', '资产处置损失',
            id='6711-资产处置损失改税收滞纳金'),
        pytest.param(
            'ACC-GL-4001', '科目4001 资本公积', '2026-11-01', '2026-11-02',
            '2026-11-21', '2026-11-22',
            '生产成本', '资本公积',
            id='4001-资本公积让号给生产成本'),
    ])
def test_rule_is_a_versioned_chain(catalog, rule_id, old_title, old_to,
                                   mid_from, mid_to, new_from,
                                   must_in, must_not_in):
    """同号不同义必须走版本链：v1 转 superseded、后继版本生效，不覆盖历史正文。

    所有版本都保留：删任一条就丢一条规则的历史形态。
    「不覆盖 v1 正文」要真断言 old.body 非空且与新版本正文不同，
    只断 title/日期/learning_card 时正文被悄悄改写也照样绿。
    """
    rules = sorted((rule for rule in catalog.rules if rule.rule_id == rule_id),
                   key=lambda item: item.version)
    assert [(rule.version, rule.status) for rule in rules] == [
        (1, 'superseded'), (2, 'superseded'), (3, 'active')], rule_id
    old, mid, current = rules
    assert (old.title, old.effective_from, old.effective_to) == (
        old_title, '2013-01-01', old_to), rule_id
    assert old.learning_card is None, rule_id
    # v1 正文必须保留且与新版本不同——这才是「不覆盖」的判据
    assert old.body, f"{rule_id} v1 正文丢失"
    assert old.body != current.body, f"{rule_id} 新版本直接覆盖了 v1 正文"
    assert (mid.supersedes_version, mid.effective_from, mid.effective_to) == (
        1, mid_from, mid_to), rule_id
    assert must_in in current.title, rule_id
    assert must_not_in not in current.title, rule_id
    assert (current.supersedes_version, current.effective_from) == (2, new_from), rule_id
    assert current.learning_card, rule_id


def test_catalog_rule_keys_are_unique(catalog):
    """全局唯一键：同一条规则同版本不得出现两次（与上面版本链用例分开，跨规则）。"""
    keys = [(item.rule_id, item.version) for item in catalog.rules]
    assert len(keys) == len(set(keys))


def test_seed_is_idempotent_and_check_passes(db, catalog):
    first = apply_catalog(db, catalog)
    db.commit()
    assert first['inserted'] == 293
    assert first['gaps_inserted'] == 32
    second = apply_catalog(db, catalog)
    db.commit()
    assert second == {
        'inserted': 0, 'updated': 0, 'unchanged': 293,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 32,
        'gaps_deleted': 0,
    }
    assert check_catalog(db, catalog) == []


def test_seed_import_is_order_independent(db, catalog):
    reversed_catalog = Catalog(rules=list(reversed(catalog.rules)), gaps=catalog.gaps)
    counts = apply_catalog(db, reversed_catalog)
    db.commit()
    assert counts['inserted'] == 293
    assert check_catalog(db, catalog) == []
    spec = next(rule for rule in catalog.rules if rule.supersedes_version is not None)
    current = db.query(KnowledgeRule).filter_by(
        rule_id=spec.rule_id, version=spec.version).one()
    previous = db.query(KnowledgeRule).filter_by(
        rule_id=spec.rule_id, version=spec.supersedes_version).one()
    assert current.supersedes_id == previous.id


def test_check_reports_missing_previous_version(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    spec = next(rule for rule in catalog.rules if rule.supersedes_version is not None)
    current = db.query(KnowledgeRule).filter_by(
        rule_id=spec.rule_id, version=spec.version).one()
    previous = db.query(KnowledgeRule).filter_by(
        rule_id=spec.rule_id, version=spec.supersedes_version).one()
    current.supersedes_id = None
    db.delete(previous)
    db.flush()

    problems = check_catalog(db, catalog)
    assert any(
        f'{spec.rule_id} v{spec.version}' in problem
        and f'supersedes 版本 {spec.supersedes_version} 不存在' in problem
        for problem in problems), problems


def test_threshold_rule_versions_and_retired_003(seeded):
    historical = knowledge_service.get_rule(seeded, 'TAX-VAT-002', as_of='2024-06-30')
    assert historical['version'] == 1
    assert historical['status'] == 'superseded'
    assert historical['primary_source']['document_no'] == '财政部 税务总局公告2023年第19号'

    before_source_split = knowledge_service.get_rule(
        seeded, 'TAX-VAT-002', as_of='2026-06-30')
    assert before_source_split['version'] == 2
    assert before_source_split['status'] == 'superseded'
    assert (before_source_split['primary_source']['document_no']
            == '财政部 税务总局公告2026年第10号')

    current = knowledge_service.get_rule(seeded, 'TAX-VAT-002', as_of='2026-10-29')
    assert current['version'] == 3
    assert current['status'] == 'active'
    assert current['primary_source']['document_no'] == '财政部 税务总局公告2026年第10号'

    retired = knowledge_service.get_rule(seeded, 'TAX-VAT-003', as_of='2026-06-30')
    assert retired['status'] == 'gap'
    assert retired['rule_id'] == 'TAX-VAT-003'


TAX_SOURCE_VERSION_SPLITS = [
    # (rule_id, 旧版本, 拆分前日期, 拆分日)：as_of 前日期解析旧版本（superseded）、
    # as_of 拆分日解析新版本（active）。TAX-CIT-001 走 v1→v2→v3 双段拆分链。
    ('TAX-CIT-001', 2, '2026-11-21', '2026-11-22'),
    ('TAX-CIT-002', 1, '2026-10-28', '2026-10-29'),
    ('TAX-CIT-004', 1, '2026-10-28', '2026-10-29'),
    ('TAX-CIT-005', 1, '2026-10-28', '2026-10-29'),
    ('TAX-CIT-006', 1, '2026-10-28', '2026-10-29'),
    ('TAX-CIT-007', 1, '2026-10-28', '2026-10-29'),
    ('TAX-SUR-001', 1, '2026-10-28', '2026-10-29'),
    ('TAX-SUR-003', 1, '2026-10-28', '2026-10-29'),
    ('TAX-SUR-007', 1, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-001', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-002', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-005', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-006', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-007', 1, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-008', 1, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-009', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-011', 2, '2026-10-28', '2026-10-29'),
    ('TAX-VAT-014', 2, '2026-10-28', '2026-10-29'),
]


@pytest.mark.parametrize('rule_id,old_version,before_date,after_date',
                         TAX_SOURCE_VERSION_SPLITS)
def test_tax_source_split_resolves_by_effective_date(seeded, rule_id, old_version,
                                                     before_date, after_date):
    """来源修订拆版本：拆分日之前解析旧版本，拆分日起解析新版本。"""
    before = knowledge_service.get_rule(seeded, rule_id, as_of=before_date)
    assert (before['version'], before['status']) == (old_version, 'superseded')
    assert before['effective_to'] == before_date
    after = knowledge_service.get_rule(seeded, rule_id, as_of=after_date)
    assert (after['version'], after['status']) == (old_version + 1, 'active')
    assert after['effective_from'] == after_date


def test_apply_over_7be53352_baseline_versions_tax_sources(db, catalog):
    """#46 回归：7be53352 完整基线（196 版本/20 卡）套当前目录，旧内容不改写。"""
    import shutil
    import tempfile
    from pathlib import Path

    from knowledge.catalog import DEFAULT_CATALOG_DIR
    from knowledge.spec import load_catalog

    def source_tuples(row):
        return sorted(
            (source.source_type, source.title, source.document_no, source.url,
             source.publish_date, source.review_date, source.excerpt,
             bool(source.is_primary)) for source in row.sources)

    fixtures = Path(__file__).resolve().parents[1] / 'fixtures'
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / 'knowledge_rules'
        shutil.copytree(DEFAULT_CATALOG_DIR, target)
        for name in ('accounts', 'report_lines', 'taxes', 'transaction_scenes'):
            (target / f'{name}.yaml').write_text(
                (fixtures / f'knowledge_rules_{name}_7be53352.yaml').read_text(encoding='utf-8'),
                encoding='utf-8')
        # 7be53352 基线第29行是显式缺口；当前 gaps.yaml 已补规则并删除缺口，
        # 这里补回旧缺口，模拟“旧库升级到当前规则”的真实起点。
        with (target / 'gaps.yaml').open('a', encoding='utf-8') as gaps_file:
            gaps_file.write(
                "- target_type: report_line\n"
                "  target_key: income_statement:29\n"
                "  reason: 7be53352 旧基线第29行缺口\n"
                "  scope: global\n"
                "  status: waived\n"
                "  source_note: 历史基线 fixture\n")
            # #164 编号改造后现役账套多了 3002/3101 两个权益编号；旧基线里没有，
            # 按同样方式补显式缺口，让历史目录能通过现役科目表的覆盖校验。
            for code, name in (('3002', '资本公积'), ('3101', '盈余公积')):
                gaps_file.write(
                    "- target_type: account\n"
                    f"  target_key: '{code}'\n"
                    f"  reason: 7be53352 旧基线无科目{code} {name}\n"
                    "  scope: global\n"
                    "  status: waived\n"
                    "  source_note: 历史基线 fixture\n")
        baseline = load_catalog(target)
        # 旧基线里的 ACC-GL-6711 v1 已被新规则替换并删除；模拟升级前清理旧重复规则。
        baseline = Catalog(
            rules=[rule for rule in baseline.rules
                   if not (rule.rule_id == 'ACC-GL-6711' and rule.version == 1)],
            gaps=baseline.gaps,
        )
    assert len(baseline.rules) == 195
    assert sum(1 for rule in baseline.rules if rule.learning_card) == 20
    assert len(baseline.gaps) == 35

    apply_catalog(db, baseline)
    db.commit()
    baseline_content = {
        (row.rule_id, row.version): (row.body, source_tuples(row), row.learning_card)
        for row in db.query(KnowledgeRule).all()
    }

    counts = apply_catalog(db, catalog)
    db.commit()
    assert counts['inserted'] == 98
    assert counts['updated'] == 164
    assert counts['unchanged'] == 31
    assert counts['gaps_inserted'] == 0
    assert counts['gaps_updated'] == 0
    assert counts['gaps_unchanged'] == 32
    assert counts['gaps_deleted'] == 3
    assert check_catalog(db, catalog) == []

    rewritten = []
    backfilled = 0
    for key, (body, sources, learning_card) in baseline_content.items():
        row = db.query(KnowledgeRule).filter_by(rule_id=key[0], version=key[1]).one()
        if row.body != body or source_tuples(row) != sources:
            rewritten.append(key)
        if learning_card is None and row.learning_card is not None:
            backfilled += 1
    assert rewritten == []
    assert backfilled == 75

    again = apply_catalog(db, catalog)
    db.commit()
    assert again == {
        'inserted': 0, 'updated': 0, 'unchanged': 293,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 32,
        'gaps_deleted': 0,
    }

    source_rows = {}
    for row in db.query(KnowledgeRule).filter(
            KnowledgeRule.rule_id.in_(
                [item[0] for item in TAX_SOURCE_VERSION_SPLITS])
    ).all():
        source_rows[(row.rule_id, row.version)] = (
            row.status, row.effective_to, row.learning_card, source_tuples(row),
        )
    for rule_id, old_version, before_date, _after_date in TAX_SOURCE_VERSION_SPLITS:
        old_spec = next((item for item in baseline.rules
                         if item.rule_id == rule_id and item.version == old_version), None)
        if old_spec is None:
            # 7be53352 基线尚无该版本（如 TAX-CIT-001 v2）：升级里它是新增，
            # 「旧版本不改写」由 rewritten 断言覆盖，这里跳过来源对比。
            continue
        status, effective_to, learning_card, sources = source_rows[(rule_id, old_version)]
        assert status == 'superseded'
        assert effective_to == before_date
        assert learning_card is None
        assert sources == sorted(
            (source.source_type, source.title, source.document_no, source.url,
             source.publish_date, source.review_date, source.excerpt,
             bool(source.is_primary)) for source in old_spec.sources)
        new_spec = next(item for item in catalog.rules
                        if item.rule_id == rule_id and item.version == old_version + 1)
        assert source_rows[(rule_id, old_version + 1)][0] == 'active'
        assert source_rows[(rule_id, old_version + 1)][3] == sorted(
            (source.source_type, source.title, source.document_no, source.url,
             source.publish_date, source.review_date, source.excerpt,
             bool(source.is_primary)) for source in new_spec.sources)


def test_apply_migrates_old_active_rule_to_new_version(db, catalog):
    """旧库里的 active 旧内容可在有 active 后继版本时一次性修正并关闭。"""
    new_v1 = next(rule for rule in catalog.rules
                  if rule.rule_id == 'TAX-CIT-002' and rule.version == 1)
    old_v1 = replace(
        new_v1, status='active', effective_to=None,
        title='小规模起征点旧口径',
        body='旧版正文：季度销售额不超过30万元免征。',
    )
    old_rules = [old_v1] + [rule for rule in catalog.rules
                            if rule.rule_id != 'TAX-CIT-002']
    apply_catalog(db, Catalog(rules=old_rules, gaps=catalog.gaps))
    db.commit()

    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(
        rule_id='TAX-CIT-002', version=1).one()
    assert row.status == 'superseded'
    assert row.title == new_v1.title
    assert check_catalog(db, catalog) == []


def test_apply_failure_leaves_no_partial_writes(db, catalog):
    """apply 中途失败时整体回滚，不留半套版本（#60 用户故事 17）。"""
    apply_catalog(db, catalog)
    db.commit()
    retired = next(item for item in catalog.rules if item.rule_id == 'TAX-VAT-003')
    broken = replace(retired, title=retired.title + ' 违规改写')
    fresh = replace(
        next(item for item in catalog.rules if item.rule_id == 'TAX-VAT-001'),
        rule_id='TAX-A0-001',
    )
    before = db.query(KnowledgeRule).count()
    with pytest.raises(CatalogError):
        apply_catalog(db, Catalog(rules=[fresh, broken] + [
            item for item in catalog.rules if item.rule_id != 'TAX-VAT-003'
        ], gaps=catalog.gaps))
    db.rollback()
    assert db.query(KnowledgeRule).count() == before
    assert db.query(KnowledgeRule).filter_by(rule_id='TAX-A0-001').count() == 0


def test_cross_period_rules_return_period_sources(seeded):
    cases = [
        ('TAX-VAT-001', '2010-06-30', 1, '增值税暂行条例'),
        ('TAX-VAT-001', '2026-06-30', 2, '增值税法'),
        ('TAX-VAT-005', '2024-06-30', 1, '财政部 税务总局公告2023年第19号'),
        ('TAX-VAT-005', '2026-06-30', 2, '国家税务总局公告2026年第4号'),
        ('TAX-VAT-006', '2023-06-30', 1, '财政部 税务总局公告2023年第19号'),
        ('TAX-VAT-006', '2026-06-30', 2, '国家税务总局公告2026年第4号'),
        ('TAX-VAT-009', '2023-06-30', 1, '财税〔2016〕36号'),
        ('TAX-VAT-009', '2026-06-30', 2, '增值税法'),
        ('TAX-VAT-011', '2024-06-30', 1, '财政部 税务总局公告2023年第19号'),
        ('TAX-VAT-011', '2026-06-30', 2, '国家税务总局公告2026年第4号'),
        ('TAX-VAT-014', '2010-06-30', 1, '增值税暂行条例'),
        ('TAX-VAT-014', '2026-06-30', 2, '增值税法'),
        ('ACC-VAT-001', '2024-06-30', 1, '财政部 税务总局公告2023年第19号'),
        ('ACC-VAT-001', '2026-06-30', 2, '财政部 税务总局公告2026年第10号'),
        ('TAX-SUR-004', '2022-06-30', 1, '财政部 税务总局公告2022年第10号'),
        ('TAX-SUR-004', '2024-06-30', 2, '财政部 税务总局公告2023年第12号'),
    ]
    for rule_id, as_of, version, expected_source in cases:
        rule = knowledge_service.get_rule(seeded, rule_id, as_of=as_of)
        assert rule['rule_id'] == rule_id
        assert rule['version'] == version, (rule_id, as_of)
        primary = rule['primary_source']
        source_text = f"{primary['document_no']} {primary['title']}"
        assert expected_source in source_text, (rule_id, as_of, source_text)


def test_apply_closes_old_active_003(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(rule_id='TAX-VAT-003', version=1).one()
    # 存量库的 003 是 active 且正文为 #36 第二版种子的原文；YAML 若改写 retired
    # 003 的正文，真实旧库会在关闭路径上因内容不一致而失败。
    row.status = 'active'
    row.effective_to = None
    row.title = '小规模2026—2027起征点（未达到30万元免征）'
    row.verification_note = ''
    db.flush()

    counts = apply_catalog(db, catalog)
    db.commit()
    db.refresh(row)
    assert row.status == 'retired'
    assert counts['updated'] == 1
    assert check_catalog(db, catalog) == []


@pytest.mark.parametrize('closed_status', ['superseded', 'retired'])
def test_historical_version_content_cannot_be_overwritten(db, catalog, closed_status):
    apply_catalog(db, catalog)
    db.commit()
    v1 = next(item for item in catalog.rules if item.rule_id == 'ACC-IS-001')
    v1_closed = replace(v1, status=closed_status, effective_to='2025-12-31')
    v2 = replace(
        v1, version=2, supersedes_version=1, status='active',
        effective_from='2026-01-01', effective_to=None,
        title='会小企02表第1行 营业收入（2026版）',
        body=v1.body + ' 2026 版按新口径解释。',
    )
    base_rules = [item for item in catalog.rules if item.rule_id != 'ACC-IS-001']
    apply_catalog(db, Catalog(rules=[v1_closed, v2] + base_rules, gaps=catalog.gaps))
    db.commit()

    changed = replace(v1_closed, body=v1_closed.body + ' 历史版本被改写。')
    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, Catalog(rules=[changed, v2] + base_rules, gaps=catalog.gaps))

    changed_source = replace(
        v1_closed,
        sources=tuple(replace(source, title=source.title + ' 改写')
                      for source in v1_closed.sources),
    )
    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, Catalog(
            rules=[changed_source, v2] + base_rules, gaps=catalog.gaps,
        ))


def test_check_reports_and_apply_removes_stale_gap(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    db.add(KnowledgeRuleGap(
        target_type='report_line', target_key='balance_sheet:1',
        scope='global', scope_key='global', reason='stale gap', status='waived',
    ))
    db.add(KnowledgeRuleGap(
        target_type='report_line', target_key='balance_sheet:1',
        scope='ledger', scope_key='ledger:1', reason='stale ledger gap',
        status='waived',
    ))
    db.commit()

    problems = check_catalog(db, catalog)
    assert any('多出缺口' in problem and 'global' in problem
               for problem in problems), problems
    assert any('多出缺口' in problem and 'ledger:1' in problem
               for problem in problems), problems

    counts = apply_catalog(db, catalog)
    db.commit()
    assert counts['gaps_deleted'] == 2
    assert db.query(KnowledgeRuleGap).filter_by(
        target_type='report_line', target_key='balance_sheet:1',
    ).count() == 0
    assert check_catalog(db, catalog) == []


def test_active_version_content_cannot_be_overwritten(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    rule = next(item for item in catalog.rules if item.rule_id == 'ACC-IS-001')
    changed = replace(rule, body=rule.body + ' 单版本内容变更。')
    changed_catalog = Catalog(
        rules=[changed if item.key == changed.key else item for item in catalog.rules],
        gaps=catalog.gaps,
    )
    with pytest.raises(CatalogError, match='禁止覆盖'):
        apply_catalog(db, changed_catalog)


def test_version_history_and_historical_resolution(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    v1 = next(item for item in catalog.rules if item.rule_id == 'ACC-IS-001')
    v1_closed = replace(v1, status='superseded', effective_to='2025-12-31')
    v2 = replace(
        v1, version=2, supersedes_version=1, status='active',
        effective_from='2026-01-01', effective_to=None,
        title='会小企02表第1行 营业收入（2026版）',
        body=v1.body + ' 2026 版按新口径解释。',
    )
    versioned = Catalog(
        rules=[v1_closed, v2] + [item for item in catalog.rules
                                 if item.rule_id != 'ACC-IS-001'],
        gaps=catalog.gaps,
    )
    apply_catalog(db, versioned)
    db.commit()

    historical = knowledge_service.get_rule(db, 'ACC-IS-001', as_of='2025-06-30')
    current = knowledge_service.get_rule(db, 'ACC-IS-001', as_of='2026-06-30')
    assert historical['version'] == 1
    assert historical['status'] == 'superseded'
    assert current['version'] == 2
    assert current['status'] == 'active'
    assert '2026版' in current['title']
    assert knowledge_service.get_rule(
        db, 'ACC-IS-001', as_of='2025-06-30', version=1)['version'] == 1
    with pytest.raises(BusinessError) as expired:
        knowledge_service.get_rule(db, 'ACC-IS-001', as_of='2026-06-30', version=1)
    assert expired.value.code == ErrorCode.KNOWLEDGE_RULE_NOT_FOUND
    with pytest.raises(BusinessError) as future:
        knowledge_service.get_rule(db, 'ACC-IS-001', as_of='2025-06-30', version=2)
    assert future.value.code == ErrorCode.KNOWLEDGE_RULE_NOT_FOUND
    assert knowledge_service.list_rules(
        db, rule_id='ACC-IS-001', version=1, as_of='2026-06-30')['items'] == []
    exact = knowledge_service.list_rules(db, rule_id='ACC-IS-001', version=1)
    assert exact['items'][0]['version'] == 1
    superseded = knowledge_service.list_rules(
        db, rule_id='ACC-IS-001', status='superseded')
    assert superseded['items'][0]['version'] == 1
    targeted = knowledge_service.list_rules(
        db, target_type='report_line', target_key='income_statement:1', version=1)
    assert targeted['items'][0]['version'] == 1


def test_ledger_rule_overrides_global(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    global_rule = db.query(KnowledgeRule).filter_by(rule_id='ACC-IS-001', version=1).one()
    ledger = KnowledgeRule(
        rule_id='ACC-IS-001', version=2, domain='accounting', scope='ledger',
        account_id=1, title='账本1覆盖营业收入规则', body='账本专用口径。',
        conditions={}, effective_from='2024-01-01', effective_to=None,
        status='active', verification_status='verified', verification_note='',
        examples=[], common_errors=[],
    )
    db.add(ledger)
    db.flush()
    source = db.query(KnowledgeRuleSource).filter_by(
        rule_version_id=global_rule.id).first()
    link = db.query(KnowledgeRuleLink).filter_by(
        rule_version_id=global_rule.id).first()
    db.add(KnowledgeRuleSource(
        rule_version_id=ledger.id, source_type=source.source_type,
        title=source.title, document_no=source.document_no, url=source.url,
        publish_date=source.publish_date, review_date=source.review_date,
        excerpt=source.excerpt, is_primary=True,
    ))
    db.add(KnowledgeRuleLink(
        rule_version_id=ledger.id, target_type=link.target_type,
        target_key=link.target_key,
    ))
    db.flush()

    assert knowledge_service.get_rule(
        db, 'ACC-IS-001', as_of='2026-06-30', account_id=1)['title'] == '账本1覆盖营业收入规则'
    assert knowledge_service.get_rule(
        db, 'ACC-IS-001', as_of='2026-06-30', account_id=2)['version'] == 1
    assert knowledge_service.get_rule(
        db, 'ACC-IS-001', as_of='2026-06-30', account_id=1,
        version=2)['title'] == '账本1覆盖营业收入规则'
    with pytest.raises(BusinessError) as leaked:
        knowledge_service.get_rule(
            db, 'ACC-IS-001', as_of='2026-06-30', account_id=2, version=2)
    assert leaked.value.code == ErrorCode.KNOWLEDGE_RULE_NOT_FOUND
    assert knowledge_service.list_rules(
        db, rule_id='ACC-IS-001', version=2, account_id=2)['items'] == []
    scoped = knowledge_service.list_rules(
        db, rule_id='ACC-IS-001', status='active', account_id=2)['items']
    assert [item['version'] for item in scoped] == [1]


def test_coverage_counts_and_five_acceptance_rows(seeded):
    coverage = knowledge_service.coverage(seeded)
    assert coverage['summary'] == {
        'total': 199, 'active': 167, 'gaps': 32, 'gap': 32, 'waived': 32,
        'pending': 0, 'pending_rules': 2, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }
    assert coverage['reports']['balance_sheet']['active'] == 33
    assert coverage['reports']['balance_sheet']['gaps'] == 20
    assert coverage['reports']['income_statement']['active'] == 25
    assert coverage['accounts']['active'] == 66
    assert coverage['taxes']['active'] == 3
    assert coverage['business_scenes']['active'] == 3
    assert coverage['transaction_scenes']['active'] == 15

    for rule_id in ('ACC-BS-039', 'ACC-BS-009', 'ACC-BS-036', 'ACC-BS-051',
                    'ACC-IS-031'):
        rule = knowledge_service.get_rule(seeded, rule_id)
        assert rule['status'] == 'active'
        assert rule['primary_source']['document_no'] or rule['primary_source']['url']
        assert rule['effective_period']


def test_describe_rule_refs_pending_and_missing(seeded):
    active = knowledge_service.describe_rule_refs(seeded, ['ACC-IS-001'])[0]
    assert active['status'] == 'active'
    assert active['version'] == 1
    assert active['document_no'] == '财会〔2011〕17号'
    # pending 样本用仍待核实的规则：TAX-CIT-001 v3 已在 #336 转 active+verified
    pending = knowledge_service.describe_rule_refs(seeded, ['TAX-CIT-004'])[0]
    assert pending['status'] == 'pending'
    assert pending['title'] == '规则待补充'
    missing = knowledge_service.describe_rule_refs(seeded, ['NO-SUCH-RULE'])
    assert missing[0]['id'] == 'RULE-PENDING'
    assert missing[0]['requested_ids'] == ['NO-SUCH-RULE']


def test_api_rules_coverage_and_explicit_gap(knowledge_client):
    hit = knowledge_client.get('/api/knowledge/rules/ACC-IS-001')
    assert hit.status_code == 200
    assert hit.json()['rule_id'] == 'ACC-IS-001'

    listed = knowledge_client.get(
        '/api/knowledge/rules?target_type=report_line&target_key=income_statement:1')
    assert listed.status_code == 200
    assert listed.json()['items'][0]['rule_id'] == 'ACC-IS-001'

    gap = knowledge_client.get(
        '/api/knowledge/rules?target_type=report_line&target_key=balance_sheet:2')
    assert gap.status_code == 200
    assert gap.json()['items'] == []
    assert gap.json()['gaps'][0]['status'] == 'waived'
    assert gap.json()['gaps'][0]['gap_reason']

    coverage = knowledge_client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200
    assert coverage.json()['summary']['missing'] == 0
    assert coverage.json()['summary']['active'] == 167

    gaps = knowledge_client.get('/api/knowledge/gaps')
    assert gaps.json()['total'] == 32
    assert gaps.json()['summary']['pending_rules'] == 2
    assert gaps.json()['pending_rule_items'][0]['target_key'] == 'cit'

    missing = knowledge_client.get('/api/knowledge/rules/NO-SUCH-RULE')
    assert missing.status_code == 404
    assert missing.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_NOT_FOUND.value

    invalid = knowledge_client.get('/api/knowledge/rules?domain=unknown')
    assert invalid.status_code == 422
    assert invalid.json()['error']['code'] == ErrorCode.KNOWLEDGE_RULE_INVALID.value


def test_mcp_tools_same_rule_id(seeded, monkeypatch):
    from mcp_server import tools as mcp_tools

    class _NoCloseSession:
        def __init__(self, session):
            self._session = session

        def __getattr__(self, name):
            return getattr(self._session, name)

        def close(self):
            return None

    monkeypatch.setattr(database, 'SessionLocal', lambda: _NoCloseSession(seeded))
    agent = mcp_tools.get_knowledge_rule({'rule_id': 'ACC-IS-001'})
    service = knowledge_service.get_rule(seeded, 'ACC-IS-001')
    assert agent['ok'] is True
    assert agent['rule_id'] == service['rule_id']
    assert agent['version'] == service['version']
    assert agent['title'] == service['title']

    searched = mcp_tools.search_knowledge_rules({
        'target_type': 'report_line', 'target_key': 'income_statement:1'})
    assert searched['ok'] is True
    assert searched['items'][0]['rule_id'] == 'ACC-IS-001'

    coverage = mcp_tools.get_knowledge_coverage({})
    assert coverage['ok'] is True
    assert coverage['summary']['missing'] == 0
    assert coverage['summary']['pending_rules'] == 2
    assert coverage['summary']['pending_targets'] == 1


def test_drift_key_sources_and_no_old_caliber(catalog):
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]

    def rule_version(rule_id, version):
        """按编号和版本取一条目录规则。"""
        return next(rule for rule in catalog.rules
                    if rule.rule_id == rule_id and rule.version == version)

    docs = ''
    for name in ('docs/业务/会计实务.md', 'docs/设计/税务引导设计.md',
                 'docs/业务/小企业会计准则.md', 'docs/业务/业务因果链.md'):
        docs += (repo_root / name).read_text(encoding='utf-8')
    for keyword in ('2023年第19号', '2026年第10号', '2026年第4号',
                    '2023年第12号', '财税〔2016〕12号', '2021年第28号',
                    '城市维护建设税法', '小企业会计准则'):
        assert keyword in docs, keyword
    for rule in catalog.rules:
        body = rule.body
        assert '12%×50%' not in body, rule.rule_id
        assert '按12%/6%合并率计算' not in body, rule.rule_id
        assert '专票一律1%' not in body, rule.rule_id
        assert '有专票就整季应税' not in body, rule.rule_id

    vat_2023 = rule_version('TAX-VAT-002', 1)
    assert '2023—2025' in vat_2023.body
    assert '不超过30万元（含本数）' in vat_2023.body
    assert '正好30万元免征' not in vat_2023.body

    vat_2026 = rule_version('TAX-VAT-002', 2)
    assert '2026—2027' in vat_2026.body
    assert '未达到30万元' in vat_2026.body
    assert '正好30万元属于达到起征点' in vat_2026.body
    assert '全部销售额计税' in vat_2026.body
    assert '正好30万元免征' not in vat_2026.body

    special = rule_version('TAX-VAT-005', 2)
    assert '全部或部分放弃免税' in special.body
    assert '其他普票/未开票交易继续免税' in special.body
    assert '不是“有专票就整季不免税”' in special.body

    edu = next(rule for rule in catalog.rules if rule.rule_id == 'TAX-SUR-005')
    assert '含本数' in edu.body
    assert '与增值税起征点不是同一规则' in edu.body

    cit = next(rule for rule in catalog.rules if rule.rule_id == 'TAX-CIT-002')
    assert '年应纳税所得额≤300万元' in cit.body
    assert '从业人数≤300人' in cit.body
    assert '资产总额≤5000万元' in cit.body
    assert '非限制和禁止行业' in cit.body

    for rule in catalog.rules:
        if rule.domain != 'tax' or rule.verification_status == 'pending':
            continue
        primary = next(source for source in rule.sources if source.is_primary)
        assert primary.source_type in ('law', 'regulation', 'official_guidance'), rule.rule_id
        assert primary.url, rule.rule_id
        assert primary.publish_date and primary.review_date, rule.rule_id
        assert any(host in primary.url for host in (
            'chinatax.gov.cn', 'mof.gov.cn', 'npc.gov.cn', 'gov.cn')), rule.rule_id

    doc_text = (repo_root / 'docs/业务/知识规则库.md').read_text(encoding='utf-8')
    assert f'{len(catalog.rules)} 个规则版本' in doc_text
    assert f'{len({rule.rule_id for rule in catalog.rules})} 个 rule_id' in doc_text
    assert f'{len(catalog.gaps)} 个显式缺口' in doc_text
    assert 'TAX-VAT-003' in doc_text and '已退役' in doc_text

def test_pending_rules_are_visible_in_coverage(seeded):
    coverage = knowledge_service.coverage(seeded)
    cit = next(item for item in coverage['taxes']['items']
               if item['target_key'] == 'cit')
    # TAX-CIT-001 v3 已在 #336 转 active+verified，待核实只剩 004/005
    assert {'TAX-CIT-004', 'TAX-CIT-005'} <= set(
        cit['pending_rule_ids'])


def test_gaps_exposes_pending_rule_items(seeded):
    result = knowledge_service.gaps(seeded)
    assert result['total'] == 32
    assert result['summary']['pending_rules'] == 2
    assert result['summary']['pending_targets'] == 1
    cit = next(item for item in result['pending_rule_items']
               if item['target_key'] == 'cit')
    assert cit['target_type'] == 'tax_type'
    # 目标代表规则跟随当前 active 版本：TAX-CIT-001 v3 转正后 cit 挂 001
    assert cit['rule_id'] == 'TAX-CIT-001'
    assert cit['pending_count'] == 2
    assert set(cit['pending_rule_ids']) == {
        'TAX-CIT-004', 'TAX-CIT-005'}

def test_rules_for_trace_degrades_version_conflict(seeded):
    from services.report_trace import rules_for_trace

    v1 = seeded.query(KnowledgeRule).filter_by(rule_id='ACC-IS-001', version=1).one()
    v2 = KnowledgeRule(
        rule_id='ACC-IS-001', version=2, domain='accounting', scope='global',
        title='冲突版本', body='同一天开始。', conditions={},
        effective_from=v1.effective_from, effective_to=None, status='active',
        verification_status='verified', verification_note='', examples=[], common_errors=[],
    )
    seeded.add(v2)
    seeded.flush()
    source = seeded.query(KnowledgeRuleSource).filter_by(rule_version_id=v1.id).first()
    link = seeded.query(KnowledgeRuleLink).filter_by(rule_version_id=v1.id).first()
    seeded.add(KnowledgeRuleSource(
        rule_version_id=v2.id, source_type=source.source_type, title=source.title,
        document_no=source.document_no, url=source.url,
        publish_date=source.publish_date, review_date=source.review_date,
        excerpt=source.excerpt, is_primary=True))
    seeded.add(KnowledgeRuleLink(
        rule_version_id=v2.id, target_type=link.target_type, target_key=link.target_key))
    seeded.flush()

    rules = rules_for_trace(seeded, ['ACC-IS-001'])
    assert rules[0]['id'] == 'RULE-CONFLICT'
    assert rules[0]['title'] == '规则版本冲突'

def test_retired_rule_id_cannot_be_reused(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    row = db.query(KnowledgeRule).filter_by(rule_id='ACC-IS-001', version=1).one()
    row.status = 'retired'
    db.flush()
    with pytest.raises(CatalogError, match='已退役'):
        apply_catalog(db, catalog)
