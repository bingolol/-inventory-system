"""#37/T8-A 交易场景目标、规则证据、缺口与覆盖统计。"""
import pytest

from knowledge.catalog import load_default_catalog
from knowledge.coverage import gap_items
from knowledge.seed import apply_catalog, check_catalog
from knowledge.spec import OFFICIAL_HOSTS
from knowledge.targets import TRANSACTION_SCENES, expected_target_map
from services import knowledge_rules as knowledge_service

IMPLEMENTED_SCENES = {
    'sales': 'ACC-TS-001',
    'purchase': 'ACC-TS-002',
    'sales_return': 'ACC-TS-003',
    'discount': 'ACC-TS-004',
    'wage': 'ACC-TS-005',
    'fixed_asset': 'ACC-TS-006',
    'intangible_asset': 'ACC-TS-007',
    'expense': 'ACC-TS-008',
}
PENDING_SCENES = {
    'personal_advance', 'asset_impairment', 'non_operating', 'deemed_sale',
    'bank_reconciliation', 'long_term_prepaid', 'reports',
}
SCENE_RULE_IDS = set(IMPLEMENTED_SCENES.values())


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
    assert set(keys) == set(IMPLEMENTED_SCENES) | PENDING_SCENES


def test_each_implemented_scene_has_evidence_backed_active_rule(catalog):
    rules = {rule.rule_id: rule for rule in catalog.rules}
    for scene_key, rule_id in IMPLEMENTED_SCENES.items():
        rule = rules[rule_id]
        assert rule.status == 'active', rule_id
        assert rule.domain == 'accounting', rule_id
        assert rule.version == 1, rule_id
        assert rule.effective_from == '2013-01-01', rule_id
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
        assert rule.learning_card, rule_id
        assert {'definition', 'judge_points', 'impact'} <= set(rule.learning_card), rule_id
        assert rule.learning_card['common_errors'], rule_id


def test_scene_rules_link_accounts_and_tax_types_without_iit(catalog):
    rules = {rule.rule_id: rule for rule in catalog.rules}
    for rule_id in SCENE_RULE_IDS:
        links = {(link.target_type, link.target_key) for link in rules[rule_id].links}
        assert any(kind == 'account' for kind, _key in links), rule_id
        assert not any(kind == 'tax_type' and key == 'iit'
                       for kind, key in links), rule_id
        if rule_id == 'ACC-TS-005':
            # 工资场景的个税逐人累计仍为显式缺口，不挂 iit 目标冒充已覆盖。
            continue
        assert ('tax_type', 'vat') in links, rule_id
    scene_ids = [rule.rule_id for rule in catalog.rules
                 if rule.rule_id.startswith('ACC-TS-')]
    assert len(scene_ids) == len(set(scene_ids)) == 8


def test_remaining_seven_scenes_are_explicit_pending_gaps(catalog):
    gaps = {(gap.target_type, gap.target_key): gap for gap in catalog.gaps}
    for scene_key in PENDING_SCENES:
        gap = gaps[('transaction_scene', scene_key)]
        assert gap.status == 'pending', scene_key
        assert 'T8-B' in gap.reason, scene_key
    assert not any(rule.rule_id.startswith('ACC-TS-') and any(
        link.target_type == 'transaction_scene' and link.target_key in PENDING_SCENES
        for link in rule.links) for rule in catalog.rules)


def test_coverage_adds_transaction_scene_group_without_missing(seeded):
    coverage = knowledge_service.coverage(seeded)
    group = coverage['transaction_scenes']
    assert group['total'] == 15
    assert group['active'] == 8
    assert group['gaps'] == 7
    assert group['pending'] == 7
    assert group['missing'] == 0
    assert group['conflicts'] == 0
    assert coverage['summary'] == {
        'total': 199, 'active': 158, 'gaps': 41,
        'pending': 7, 'pending_rules': 3, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }
    active = {item['target_key'] for item in group['items']
              if item['status'] == 'active'}
    pending = {item['target_key'] for item in group['items']
               if item['status'] == 'pending'}
    assert active == set(IMPLEMENTED_SCENES)
    assert pending == PENDING_SCENES
    assert all(item['rule_id'] in SCENE_RULE_IDS for item in group['items']
               if item['status'] == 'active')
    assert all(item['rule_id'] is None for item in group['items']
               if item['status'] == 'pending')
    gap_keys = {(item['target_type'], item['target_key']) for item in gap_items(coverage)}
    assert {('transaction_scene', key) for key in PENDING_SCENES} <= gap_keys


def test_scene_rules_are_searchable_and_gaps_are_returned(seeded):
    result = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='sales')
    assert [item['rule_id'] for item in result['items']] == ['ACC-TS-001']
    assert {'target_type': 'transaction_scene', 'target_key': 'sales'} in \
        result['items'][0]['links']

    keyword = knowledge_service.list_rules(seeded, q='商业折扣')
    assert 'ACC-TS-004' in {item['rule_id'] for item in keyword['items']}

    gap = knowledge_service.list_rules(
        seeded, target_type='transaction_scene', target_key='personal_advance')
    assert gap['items'] == []
    assert gap['gaps'][0]['status'] == 'pending'
    assert gap['gaps'][0]['target_type'] == 'transaction_scene'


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


def test_seed_is_idempotent_with_scene_rules(db, catalog):
    first = apply_catalog(db, catalog)
    db.commit()
    assert first['inserted'] == 189
    assert first['gaps_inserted'] == 41
    second = apply_catalog(db, catalog)
    db.commit()
    assert second == {
        'inserted': 0, 'updated': 0, 'unchanged': 189,
        'gaps_inserted': 0, 'gaps_updated': 0, 'gaps_unchanged': 41,
        'gaps_deleted': 0,
    }
    assert check_catalog(db, catalog) == []


def test_mcp_search_schema_includes_transaction_scene():
    from mcp_server import tools as mcp_tools

    tool = next(item for item in mcp_tools.TOOL_TEMPLATES
                if item['name'] == 'search_knowledge_rules')
    assert 'transaction_scene' in tool['inputSchema']['properties']['target_type']['enum']
