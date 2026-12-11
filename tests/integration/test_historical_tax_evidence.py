"""历史税务证据只保存外部事实，不影响税务状态和会计凭证。"""
from helpers import make_headers, unwrap


def test_history_evidence_saved_for_user_and_agent_without_accounting_effect(client):
    human = make_headers(operator='user')
    agent = make_headers(operator='user')
    moves_before = client.get('/api/finance/journal/moves', headers=human)
    status_before = client.get('/api/tax/declaration-status?period=2026-Q3', headers=human)
    assert moves_before.status_code == 200, moves_before.text
    assert status_before.status_code == 200, status_before.text
    before_moves = moves_before.json()
    before_status = status_before.json()
    payload = {
        'record_type': 'payment', 'tax_name': '企业所得税', 'period_start': '2026-07-01',
        'period_end': '2026-09-30', 'amount': '375.42',
        'reported_date': '2026-10-23', 'payer_date': '2026-10-26',
        'payer_name': '虚构垫付人', 'payer_basis': '用户说明，待核支付凭证',
        'source_key': 'fictional-screenshot-row-1', 'source_reference': '虚构缴款截图第1行',
        'verification_status': 'pending', 'notes': '两个日期存在差异'
    }
    response = client.post('/api/historical-tax-evidence', headers=agent, json=payload)
    assert response.status_code == 200, response.text
    created = unwrap(response.json())
    assert created['reported_date'] == '2026-10-23'
    assert created['payer_date'] == '2026-10-26'
    assert created['verification_status'] == 'pending'
    result = client.get('/api/historical-tax-evidence', headers=human).json()
    assert result['total'] == 1
    assert result['items'][0]['id'] == created['id']
    moves_after = client.get('/api/finance/journal/moves', headers=human)
    status_after = client.get('/api/tax/declaration-status?period=2026-Q3', headers=human)
    assert moves_after.status_code == 200, moves_after.text
    assert status_after.status_code == 200, status_after.text
    assert moves_after.json() == before_moves
    assert status_after.json() == before_status


def _fact(source_key='fictional-1', **changes):
    return {'record_type': 'declaration', 'tax_name': '虚构税费',
            'source_key': source_key, 'source_reference': '虚构截图第 1 行',
            'verification_status': 'pending', **changes}


def test_duplicate_source_is_rejected_and_correction_preserves_original(client):
    h = make_headers(operator='user')
    first = client.post('/api/historical-tax-evidence', headers=h, json=_fact(amount='87.84'))
    assert first.status_code == 200, first.text
    first_id = first.json()['id']
    duplicate = client.post('/api/historical-tax-evidence', headers=h, json=_fact(amount='87.76'))
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()['error']['code'] == 'DUPLICATE_ENTRY'
    correction = client.post('/api/historical-tax-evidence', headers=h,
                            json=_fact('fictional-1-correction', amount='87.76', supersedes_id=first_id,
                                       notes='虚构更正依据'))
    assert correction.status_code == 200, correction.text
    evidence = client.get('/api/historical-tax-evidence', headers=h).json()['items']
    assert len(evidence) == 2
    assert evidence[0]['amount'] == '87.84'
    assert evidence[1]['amount'] == '87.76'
    assert evidence[1]['supersedes_id'] == first_id
    repeated = client.post('/api/historical-tax-evidence', headers=h,
                           json=_fact('fictional-another-correction', supersedes_id=first_id, notes='虚构更正依据'))
    assert repeated.status_code == 409, repeated.text


def test_evidence_is_separate_per_ledger_and_no_cross_ledger_correction(client):
    human = make_headers(operator='user')
    original = client.post('/api/historical-tax-evidence', headers=human, json=_fact())
    assert original.status_code == 200, original.text
    from uuid import uuid4
    other = client.post('/api/accounts', headers=human,
                        json={"taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city', 'name': '虚构另一账本', 'code': f'evidence-{uuid4().hex}', 'type': 'company'})
    assert other.status_code == 200, other.text
    other_headers = make_headers(operator='user', account_id=other.json()['id'])
    assert client.get('/api/historical-tax-evidence', headers=other_headers).json()['total'] == 0
    blocked = client.post('/api/historical-tax-evidence', headers=other_headers,
                          json=_fact('fictional-foreign', supersedes_id=original.json()['id']))
    assert blocked.status_code == 422, blocked.text
    new = client.post('/api/historical-tax-evidence', headers=other_headers, json=_fact())
    assert new.status_code == 200, new.text
    assert client.get('/api/historical-tax-evidence', headers=human).json()['total'] == 1


def test_missing_and_unconfirmed_facts_are_not_guessed(client):
    h = make_headers(operator='user')
    result = client.post('/api/historical-tax-evidence', headers=h, json=_fact())
    assert result.status_code == 200, result.text
    row = result.json()
    assert row['amount'] is None and row['period_start'] is None and row['reported_date'] is None
    assert row['payer_name'] is None and row['verification_status'] == 'pending'
    broken = client.post('/api/historical-tax-evidence', headers=h,
                         json=_fact('fictional-invalid', period_start='2026-07-01'))
    assert broken.status_code == 422, broken.text
