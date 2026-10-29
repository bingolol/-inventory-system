"""#37 交易场景目标、规则证据、缺口与覆盖统计（T8-A 前 8 类 + T8-B 后 7 类）。"""
import pytest

from knowledge.catalog import load_default_catalog
from knowledge.coverage import gap_items
from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import Catalog, GapSpec, OFFICIAL_HOSTS
from knowledge.targets import TRANSACTION_SCENES, expected_target_map
from services import knowledge_rules as knowledge_service

SCENE_RULES = {
    'sales': 'ACC-TS-001',
    'purchase': 'ACC-TS-002',
    'sales_return': 'ACC-TS-003',
    'discount': 'ACC-TS-004',
    'wage': 'ACC-TS-005',
    'fixed_asset': 'ACC-TS-006',
    'intangible_asset': 'ACC-TS-007',
    'expense': 'ACC-TS-008',
    'personal_advance': 'ACC-TS-009',
    'asset_impairment': 'ACC-TS-010',
    'non_operating': 'ACC-TS-011',
    'deemed_sale': 'ACC-TS-012',
    'bank_reconciliation': 'ACC-TS-013',
    'long_term_prepaid': 'ACC-TS-014',
    'reports': 'ACC-TS-015',
}
SCENE_RULE_IDS = set(SCENE_RULES.values())
T8B_SCENE_KEYS = {
    'personal_advance', 'asset_impairment', 'non_operating', 'deemed_sale',
    'bank_reconciliation', 'long_term_prepaid', 'reports',
}
T8B_SCENE_RULE_IDS = {SCENE_RULES[key] for key in T8B_SCENE_KEYS}
# 规则版本的生效起点按所引现行依据确定；不是所有场景都从 2013-01-01 开始。
SCENE_EFFECTIVE_FROM = {
    'deemed_sale': '2026-01-01',
    'bank_reconciliation': '2024-07-01',
}
VAT_SCENES = {
    'sales', 'purchase', 'sales_return', 'discount', 'fixed_asset',
    'intangible_asset', 'expense', 'personal_advance', 'asset_impairment',
    'non_operating', 'deemed_sale', 'long_term_prepaid',
}
# 银行对账和报表是会计场景，规则不硬挂税种目标；其他场景按业务关联 vat。
ACCOUNT_ONLY_SCENES = {'bank_reconciliation', 'reports'}


@pytest.fixture
def catalog():
    return load_default_catalog()


@pytest.fixture
def seeded(db, catalog):
    apply_catalog(db, catalog)
    db.commit()
    return db


def test_fifteen_transaction_scene_keys_are_expected_targets():
    keys = [key for key, _label in TRANSACTION_SCENES]
    assert len(keys) == len(set(keys)) == 15
    expected = expected_target_map()
    for key, label in TRANSACTION_SCENES:
        target = expected[('transaction_scene', key)]
        assert target['label'] == f'{key} {label}'
    assert set(keys) == set(SCENE_RULES)


def test_each_scene_has_evidence_backed_active_rule(catalog):
    rules = {rule.rule_id: rule for rule in catalog.rules}
    for scene_key, rule_id in SCENE_RULES.items():
        rule = rules[rule_id]
        assert rule.status == 'active', rule_id
        assert rule.domain == 'accounting', rule_id
        assert rule.version == 1, rule_id
        assert rule.effective_from == SCENE_EFFECTIVE_FROM.get(
            scene_key, '2013-01-01'), rule_id
        assert rule.verification_status == 'verified', rule_id
        assert any(link.target_type == 'transaction_scene'
                   and link.target_key == scene_key for link in rule.links), rule_id
        primaries = [source for source in rule.sources if source.is_primary]
        assert len(primaries) == 1, rule_id
        primary = primaries[0]
        assert primary.source_type in ('law', 'regulation', 'official_guidance'), rule_id
        assert primary.document_no or primary.url, rule_id
        assert primary.publish_date and primary.review_date, rule_id
        assert primary.url.startswith('http'), rule_id
        host = primary.url.split('/')[2]
        assert any(host == allowed or host.endswith('.' + allowed)
                   for allowed in OFFICIAL_HOSTS), rule_id
        for source in rule.sources:
            if source.source_type not in ('law', 'regulation', 'official_guidance'):
                continue
            assert source.document_no or source.url, (rule_id, source.title)
            assert source.publish_date and source.review_date, (rule_id, source.title)
        assert rule.learning_card, rule_id
        assert {'definition', 'judge_points', 'impact'} <= set(rule.learning_card), rule_id
        assert rule.learning_card['common_errors'], rule_id


def test_scene_rules_link_accounts_and_tax_types_without_iit(catalog):
    rules = {rule.rule_id: rule for rule in catalog.rules}
    for scene_key, rule_id in SCENE_RULES.items():
        links = {(link.target_type, link.target_key) for link in rules[rule_id].links}
        assert any(kind == 'account' for kind, _key in links), rule_id
        assert not any(kind == 'tax_type' and key == 'iit'
                       for kind, key in links), rule_id
        if scene_key in ACCOUNT_ONLY_SCENES:
            assert not any(kind == 'tax_type' for kind, _key in links), rule_id
        if scene_key in VAT_SCENES:
            assert ('tax_type', 'vat') in links, rule_id
    scene_ids = [rule.rule_id for rule in catalog.rules
                 if rule.rule_id.startswith('ACC-TS-')]
    assert len(scene_ids) == len(set(scene_ids)) == 15
    assert set(scene_ids) == SCENE_RULE_IDS


def test_new_scene_rules_cite_verified_official_clauses(catalog):
    rules = {rule.rule_id: rule for rule in catalog.rules}
    expected_clause = {
        'ACC-TS-009': ('财会〔2011〕17号', '第九条'),
        'ACC-TS-010': ('财会〔2011〕17号', '第六条'),
        'ACC-TS-011': ('财会〔2011〕17号', '第六十八条'),
        'ACC-TS-012': ('2024-12-25', '第五条'),
        'ACC-TS-013': ('中华人民共和国主席令第二十八号', '第十七条'),
        'ACC-TS-014': ('财会〔2011〕17号', '第四十三条'),
        'ACC-TS-015': ('财会〔2011〕17号', '第七十九条'),
    }
    for rule_id, (needle, clause) in expected_clause.items():
        rule = rules[rule_id]
        primary = next(source for source in rule.sources if source.is_primary)
        assert needle in (primary.document_no, primary.publish_date), rule_id
        assert clause in primary.excerpt, rule_id


def test_all_fifteen_scenes_covered_without_pending_gaps(catalog):
    gaps = {(gap.target_type, gap.target_key): gap for gap in catalog.gaps}
    assert not any(
        target_type == 'transaction_scene' for target_type, _key in gaps)
    rule_scenes = {
        link.target_key for rule in catalog.rules
        if rule.rule_id in SCENE_RULE_IDS
        for link in rule.links if link.target_type == 'transaction_scene'
    }
    assert rule_scenes == set(SCENE_RULES)


def test_coverage_adds_transaction_scene_group_without_missing(seeded):
    coverage = knowledge_service.coverage(seeded)
    group = coverage['transaction_scenes']
    assert group['total'] == 15
    assert group['active'] == 15
    assert group['gaps'] == 0
    assert group['pending'] == 0
    assert group['missing'] == 0
    assert group['conflicts'] == 0
    assert coverage['summary'] == {
        'total': 199, 'active': 165, 'gaps': 34, 'gap': 34, 'waived': 34,
        'pending': 0, 'pending_rules': 3, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }
    active = {item['target_key'] for item in group['items']
              if item['status'] == 'active'}
    assert active == set(SCENE_RULES)
    assert all(item['rule_id'] in SCENE_RULE_IDS for item in group['items'])
    gap_keys = {(item['target_type'], item['target_key']) for item in gap_items(coverage)}
    assert not {('transaction_scene', key) for key in SCENE_RULES} & gap_keys


def test_scene_rules_are_searchable_and_gaps_are_returned(seeded):
    result = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='sales')
    assert [item['rule_id'] for item in result['items']] == ['ACC-TS-001']
    assert {'target_type': 'transaction_scene', 'target_key': 'sales'} in \
        result['items'][0]['links']

    keyword = knowledge_service.list_rules(seeded, q='商业折扣')
    assert 'ACC-TS-004' in {item['rule_id'] for item in keyword['items']}

    personal = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='personal_advance')
    assert [item['rule_id'] for item in personal['items']] == ['ACC-TS-009']
    assert personal['gaps'] == []

    deemed = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='deemed_sale')
    assert [item['rule_id'] for item in deemed['items']] == ['ACC-TS-012']
    assert deemed['items'][0]['effective_from'] == '2026-01-01'

    bank = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='bank_reconciliation')
    assert [item['rule_id'] for item in bank['items']] == ['ACC-TS-013']
    assert not any(link['target_type'] == 'tax_type' for link in bank['items'][0]['links'])

    # 已建 active 规则的目标不再返回 pending 缺口；缺口清单只保留其他目标。
    gaps = knowledge_service.gaps(seeded)
    assert not any(item['target_type'] == 'transaction_scene'
                   for item in gaps['items'])


def test_wage_scene_card_guides_iit_but_keeps_iit_gap(seeded):
    rule = knowledge_service.get_rule(seeded, 'ACC-TS-005')
    card = rule['learning_card']
    assert '累计预扣' in card['judge_points']
    assert 'iit' in card['judge_points']
    assert '国家税务总局公告2018年第61号' in card['judge_points']
    assert ('tax_type', 'iit') not in {
        (link['target_type'], link['target_key']) for link in rule['links']}
    coverage = knowledge_service.coverage(seeded)
    iit = next(item for item in coverage['taxes']['items']
               if item['target_key'] == 'iit')
    assert iit['status'] != 'active'
    assert iit['rule_ids'] == []


def test_seed_replaces_t8a_pending_scene_gaps(db, catalog):
    """从 T8-A 的 7 个 pending 缺口升级：新增 7 条规则并删除 7 个旧缺口。"""
    t8a = Catalog(
        rules=[rule for rule in catalog.rules
               if rule.rule_id not in T8B_SCENE_RULE_IDS],
        gaps=list(catalog.gaps) + [
            GapSpec(target_type='transaction_scene', target_key=key,
                    reason='T8-A pending', status='pending',
                    source_note='T8-A')
            for key in sorted(T8B_SCENE_KEYS)
        ],
    )
    first = apply_catalog(db, t8a)
    db.commit()
    assert first['inserted'] == 207
    assert first['gaps_inserted'] == 41

    upgrade = apply_catalog(db, catalog)
    db.commit()
    assert upgrade['inserted'] == 7
    assert upgrade['updated'] == 0
    assert upgrade['gaps_inserted'] == 0
    assert upgrade['gaps_deleted'] == 7
    assert check_catalog(db, catalog) == []


def test_seed_is_idempotent_with_scene_rules(db, catalog):
    first = apply_catalog(db, catalog)
    db.commit()
    assert first['inserted'] == 214
    assert first['gaps_inserted'] == 34
    second = apply_catalog(db, catalog)
    db.commit()
    assert second == {
        'inserted': 0, 'updated': 0, 'unchanged': 214,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 34,
        'gaps_deleted': 0,
    }
    assert check_catalog(db, catalog) == []


def test_mcp_search_schema_includes_transaction_scene():
    from mcp_server import tools as mcp_tools

    tool = next(item for item in mcp_tools.TOOL_TEMPLATES
                if item['name'] == 'search_knowledge_rules')
    assert 'transaction_scene' in tool['inputSchema']['properties']['target_type']['enum']
