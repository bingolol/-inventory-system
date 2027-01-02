"""Real HTTP dual-ledger negative control for the same reversal entrypoint."""
import uuid

import models
from models_finance import AccountMove
from operation_result import EntityType
from tests.integration.test_project_ledger_http import HEADERS, _error, _outsource, _project


def test_other_ledger_cannot_reverse_original_even_with_expected_project(db, client):
    project_a = _project(client, f'隔离甲-{uuid.uuid4().hex[:6]}')
    _outsource(client, project_a, '84.00', '2026-06-10')
    first = client.post('/api/projects/transfers', json={
        'project_id': project_a, 'transfer_date': '2026-06-30',
    }, headers=HEADERS)
    assert first.status_code == 200, first.text
    batch_id = first.json()['entity_id']
    other = client.post('/api/accounts', headers=HEADERS, json={
        'name': f'隔离乙-{uuid.uuid4().hex[:6]}', 'code': f'SCOPE-{uuid.uuid4().hex[:6]}',
        'type': 'company', 'taxpayer_type': 'general', 'urban_tax_rate_tier': 'city',
    })
    assert other.status_code == 200, other.text
    account_b = other.json()['id']
    assert account_b != 1
    other_headers = {**HEADERS, 'X-Account-ID': str(account_b)}
    before = db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value, source_id=batch_id).count()
    assert before == 1
    forbidden = client.post('/api/projects/transfers/reverse', headers=other_headers, json={
        'transfer_id': batch_id, 'expected_project_id': project_a,
    })
    assert forbidden.status_code == 404, forbidden.text
    assert _error(forbidden)['code'] == 'PROJECT_TRANSFER_NOT_FOUND'
    db.expire_all()
    batch = db.query(models.ProjectCostTransfer).filter_by(account_id=1, id=batch_id).one()
    assert batch.status == 'posted'
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value, source_id=batch_id).count() == before
