"""#37 交易场景规则经主应用 API 的覆盖与检索验收（T8-A 前 8 类 + T8-B 后 7 类）。"""
from knowledge.catalog import load_default_catalog
from knowledge.seed import apply_catalog

SCENES = {
    'sales', 'purchase', 'sales_return', 'discount', 'wage', 'fixed_asset',
    'intangible_asset', 'expense', 'personal_advance', 'asset_impairment',
    'non_operating', 'deemed_sale', 'bank_reconciliation',
    'long_term_prepaid', 'reports',
}


def _seed(db):
    apply_catalog(db, load_default_catalog())
    db.commit()


def test_transaction_scene_coverage_through_main_app(client, db):
    _seed(db)

    coverage = client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200, coverage.text
    group = coverage.json()['transaction_scenes']
    assert group['total'] == 15
    assert group['active'] == 15
    assert group['gaps'] == 0
    assert group['pending'] == 0
    assert group['missing'] == 0
    assert group['conflicts'] == 0
    summary = coverage.json()['summary']
    assert summary == {
        'total': 199, 'active': 166, 'gaps': 33, 'gap': 33, 'waived': 33,
        'pending': 0, 'pending_rules': 3, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }
    assert {item['target_key'] for item in group['items']} == SCENES

    gaps = client.get('/api/knowledge/gaps')
    assert gaps.status_code == 200, gaps.text
    assert gaps.json()['total'] == summary['gaps']
    assert not any(item['target_type'] == 'transaction_scene'
                   for item in gaps.json()['items'])


def test_transaction_scene_rules_through_api(client, db):
    _seed(db)

    hit = client.get('/api/knowledge/rules', params={
        'target_type': 'transaction_scene', 'target_key': 'sales'})
    assert hit.status_code == 200, hit.text
    assert [item['rule_id'] for item in hit.json()['items']] == ['ACC-TS-001']
    item = hit.json()['items'][0]
    assert item['status'] == 'active'
    assert item['primary_source']['document_no'] == '财会〔2011〕17号'
    assert item['primary_source']['publish_date']
    assert item['primary_source']['review_date']
    assert {'target_type': 'tax_type', 'target_key': 'vat'} in item['links']
    assert any(link['target_type'] == 'account' for link in item['links'])

    personal = client.get('/api/knowledge/rules', params={
        'target_type': 'transaction_scene', 'target_key': 'personal_advance'})
    assert personal.status_code == 200, personal.text
    assert [entry['rule_id'] for entry in personal.json()['items']] == ['ACC-TS-009']
    assert personal.json()['items'][0]['status'] == 'active'
    assert personal.json()['gaps'] == []

    deemed = client.get('/api/knowledge/rules/ACC-TS-012')
    assert deemed.status_code == 200, deemed.text
    assert deemed.json()['effective_from'] == '2026-01-01'
    assert deemed.json()['primary_source']['url'].startswith(
        'https://fgk.chinatax.gov.cn/')

    bank = client.get('/api/knowledge/rules/ACC-TS-013')
    assert bank.status_code == 200, bank.text
    assert bank.json()['primary_source']['document_no'] == '中华人民共和国主席令第二十八号'
    assert not any(link['target_type'] == 'tax_type' for link in bank.json()['links'])

    wage = client.get('/api/knowledge/rules/ACC-TS-005')
    assert wage.status_code == 200, wage.text
    card = wage.json()['learning_card']
    assert '累计预扣' in card['judge_points']
    assert 'iit' in card['judge_points']
    assert ('tax_type', 'iit') not in {
        (link['target_type'], link['target_key']) for link in wage.json()['links']}

    taxes = client.get('/api/knowledge/coverage').json()['taxes']['items']
    iit = next(entry for entry in taxes if entry['target_key'] == 'iit')
    assert iit['status'] != 'active'
    assert iit['rule_ids'] == []
