"""#36 知识规则：主应用 API 与申报模板行次一致性集成测试。"""
from knowledge.catalog import RULE_CATALOG
from knowledge.report_rows import TEMPLATE_REPORT_ROWS
from knowledge.seed import seed_rules
from helpers import make_headers


def test_knowledge_api_through_main(client, db):
    seed_rules(db, RULE_CATALOG)
    db.commit()

    hit = client.get('/api/knowledge-rules/KR-IS-01')
    assert hit.status_code == 200, hit.text
    assert hit.json()['rule_id'] == 'KR-IS-01'
    assert hit.json()['status'] == 'active'

    coverage = client.get('/api/knowledge-rules/coverage')
    assert coverage.status_code == 200, coverage.text
    assert coverage.json()['summary']['missing'] == 0
    assert coverage.json()['summary']['active'] == 147

    missing = client.get('/api/knowledge-rules/KR-NOT-EXIST')
    assert missing.status_code == 404
    assert missing.json()['error']['code'] == 'KNOWLEDGE_RULE_NOT_FOUND'


def test_template_rows_match_knowledge_mapping(client):
    response = client.get(
        '/api/financial-reports/cwbb-xqykjzz?report_type=monthly&date=2026-06-30',
        headers=make_headers())
    assert response.status_code == 200, response.text
    report = response.json()

    for statement, rows in TEMPLATE_REPORT_ROWS.items():
        actual = [(row['line_no'], row['name']) for row in report[statement]]
        expected = [(line_no, name) for line_no, name, _keys in rows]
        assert actual == expected, statement
