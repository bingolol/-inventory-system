"""Actual scoped project pages and candidates do not cross ledgers."""
from tests.helpers import headers


def test_project_named_reads_reject_foreign_project_and_keep_real_totals(client):
    first = headers()
    project = client.post('/api/projects', headers=first, json={'name': '合成项目读回', 'status': 'active'})
    assert project.status_code == 200, project.text
    pid = project.json()['data']['id']
    advance = client.post('/api/personal-advances', headers=first, json={
        'advancer_name': '合成垫付人', 'amount': '5387.00', 'advance_date': '2026-06-30',
        'debit_account_code': '4001', 'description': '合成硬件原单',
    })
    assert advance.status_code == 200, advance.text
    aid = advance.json()['entity_id']
    other = client.post('/api/accounts', headers=first, json={
        'name': '合成项目隔离账本', 'code': 'SYN-PROJECT-ISO', 'type': 'company',
        'taxpayer_type': 'general', 'urban_tax_rate_tier': 'city',
    })
    assert other.status_code == 200, other.text
    second = headers(other.json()['id'])
    for suffix in ('cost-entries', 'transfers'):
        result = client.get(f'/api/projects/{pid}/{suffix}', headers=first)
        assert result.status_code == 200, result.text
        assert result.json()['project_id'] == pid
        assert result.json()['total'] == len(result.json()['items'])
        assert client.get(f'/api/projects/{pid}/{suffix}', headers=second).status_code == 404
    own = client.get('/api/projects/collectable-advances', headers=first)
    foreign = client.get('/api/projects/collectable-advances', headers=second)
    assert own.status_code == foreign.status_code == 200
    assert any(row['id'] == aid and row['collectable'] for row in own.json()['items'])
    assert all(row['id'] != aid for row in foreign.json()['items'])
