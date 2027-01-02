"""Exercise the actual HTTP todo owner with two independently authorized ledgers."""
from tests.helpers import headers


def test_todo_response_identifies_the_selected_ledger(client):
    first = headers()
    created = client.post('/api/accounts', headers=first, json={
        'name': '合成待办隔离账本', 'code': 'SYN-TODO-ISO', 'type': 'company',
        'taxpayer_type': 'general', 'urban_tax_rate_tier': 'city',
    })
    assert created.status_code == 200, created.text
    second_id = created.json()['id']
    for hdr in (first, headers(second_id)):
        response = client.get('/api/business-todos', params={'as_of': '2026-10-24'}, headers=hdr)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['account_id'] == int(hdr['X-Account-ID'])
        assert result['as_of'] == '2026-10-24'
        assert result['active_count'] == sum(row['status'] != 'deferred' for row in result['items'])
