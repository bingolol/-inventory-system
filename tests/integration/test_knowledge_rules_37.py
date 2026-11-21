"""#37/T7 学习卡与规则检索经主应用 API 的集成验收。"""
from knowledge.catalog import load_default_catalog
from knowledge.seed import apply_catalog


def _seed(db):
    apply_catalog(db, load_default_catalog())
    db.commit()


def test_learning_card_through_main_app(client, db):
    _seed(db)

    hit = client.get('/api/knowledge/rules/ACC-BS-036')
    assert hit.status_code == 200, hit.text
    card = hit.json()['learning_card']
    assert card['definition'].startswith('应交税费=')
    assert card['judge_points'].startswith('逐明细科目')
    assert card['common_errors']

    plain = client.get('/api/knowledge/rules/ACC-CF-004')
    assert plain.status_code == 200
    assert plain.json()['learning_card'] is None

    gap = client.get('/api/knowledge/rules/TAX-VAT-003')
    assert gap.status_code == 200
    assert gap.json()['status'] == 'gap'
    assert gap.json()['title'] == '规则待补充'


def test_rule_search_and_coverage_counts_match_api(client, db):
    _seed(db)

    searched = client.get('/api/knowledge/rules', params={'q': '权益虚增'})
    assert searched.status_code == 200, searched.text
    assert [item['rule_id'] for item in searched.json()['items']] == ['ACC-BS-051']

    by_target = client.get('/api/knowledge/rules', params={
        'target_type': 'report_line', 'target_key': 'balance_sheet:39'})
    assert by_target.status_code == 200
    item = by_target.json()['items'][0]
    assert item['rule_id'] == 'ACC-BS-039'
    assert item['links'] == [{'target_type': 'report_line',
                              'target_key': 'balance_sheet:39'}]
    assert item['primary_source']['document_no'] == '财会〔2011〕17号'

    coverage = client.get('/api/knowledge/coverage')
    assert coverage.status_code == 200
    summary = coverage.json()['summary']
    assert summary == {
        'total': 199, 'active': 167, 'gaps': 32, 'gap': 32, 'waived': 32,
        'pending': 0, 'pending_rules': 2, 'pending_targets': 1,
        'missing': 0, 'conflicts': 0,
    }

    gaps = client.get('/api/knowledge/gaps')
    assert gaps.status_code == 200
    assert gaps.json()['total'] == summary['gaps']
    assert gaps.json()['summary'] == summary
