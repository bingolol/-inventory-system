"""#37/T8-A 交易场景规则经主应用 API 的覆盖与检索验收。"""
from knowledge.catalog import load_default_catalog
from knowledge.seed import apply_catalog


def _seed(db):
    apply_catalog(db, load_default_catalog())
    db.commit()


def test_transaction_scene_coverage_through_main_app(client, db):
    _seed(db)

    coverage = client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200, coverage.text
    group = coverage.json()['transaction_scenes']
    assert group['total'] == 15
    assert group['active'] == 8
    assert group['gaps'] == 7
    assert group['pending'] == 7
    assert group['missing'] == 0
    assert group['conflicts'] == 0
    summary = coverage.json()['summary']
    assert summary == {
        'total': 199, 'active': 158, 'gaps': 41,
        'pending': 7, 'pending_rules': 3, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }

    gaps = client.get('/api/knowledge/gaps')
    assert gaps.status_code == 200, gaps.text
    assert gaps.json()['total'] == summary['gaps']
    pending_scenes = {
        item['target_key'] for item in gaps.json()['items']
        if item['target_type'] == 'transaction_scene'
    }
    assert pending_scenes == {
        'personal_advance', 'asset_impairment', 'non_operating', 'deemed_sale',
        'bank_reconciliation', 'long_term_prepaid', 'reports',
    }
    assert all(item['status'] == 'pending' for item in gaps.json()['items']
               if item['target_type'] == 'transaction_scene')


def test_transaction_scene_rule_and_gap_through_api(client, db):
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

    gap = client.get('/api/knowledge/rules', params={
        'target_type': 'transaction_scene', 'target_key': 'personal_advance'})
    assert gap.status_code == 200, gap.text
    assert gap.json()['items'] == []
    assert gap.json()['gaps'][0]['status'] == 'pending'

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
