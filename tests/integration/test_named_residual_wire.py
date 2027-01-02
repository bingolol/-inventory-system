"""Actual original identities for intake, tax check and receipt replay."""
from tests.helpers import headers


def test_intake_business_and_tax_check_are_scoped(client):
    first = headers()
    other = client.post('/api/accounts', headers=first, json={
        'name': '合成隔离账本', 'code': 'SYN-RESIDUAL-ISO', 'type': 'company',
        'taxpayer_type': 'general', 'urban_tax_rate_tier': 'city',
    })
    assert other.status_code == 200, other.text
    second = headers(other.json()['id'])
    upload = client.post('/api/intakes/upload', headers=first,
                         files={'file': ('合成资料.pdf', b'%PDF-synthetic-residual', 'application/pdf')})
    assert upload.status_code == 200, upload.text
    iid = upload.json()['id']
    result = client.get(f'/api/intakes/{iid}/business', headers=first)
    assert result.status_code == 200, result.text
    assert result.json()['intake_id'] == iid
    assert client.get(f'/api/intakes/{iid}/business', headers=second).status_code == 404
    for hdr in (first, second):
        response = client.get('/api/tax/check', params={'period': '2026-09'}, headers=hdr)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['period'] == '2026-09' and body['period_start'] == '2026-09-01'
        assert isinstance(body['checks'], list) and isinstance(body['segments'], list)


def test_receipt_create_and_replay_return_the_exact_original(client, db, monkeypatch):
    from routers import receipts
    from schemas.common import OperationResultOut
    old_wire=[]
    dispatch=receipts.dispatch
    def capture(*args,**kwargs):
        result=dispatch(*args,**kwargs)
        old_wire.append(OperationResultOut.model_validate(result).model_dump(
            mode='json',by_alias=True,exclude_unset=True))
        return result
    monkeypatch.setattr(receipts,'dispatch',capture)
    from tests.integration.test_cash_serialization import _receipt_payload, _seed_bank
    from models import Receipt
    bank = _seed_bank(client)
    payload = _receipt_payload(client, bank)
    sale = payload.pop('sale_order_id')
    payload.update(receipt_type='sale', related_entity_type='sale_order',
                   related_entity_id=sale, description='')
    results = [client.post('/api/receipts', headers=headers(), json=payload) for _ in range(2)]
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    bodies = [r.json() for r in results]
    assert bodies == old_wire
    assert bodies[0]['success'] is True and bodies[1]['success'] is True
    assert bodies[0]['entity_type'] == bodies[1]['entity_type'] == 'receipt'
    assert bodies[0]['entity_id'] == bodies[1]['entity_id']
    for body in bodies:
        original = body['data']
        assert original['id'] == body['entity_id'] and original['account_id'] == int(headers()['X-Account-ID'])
        for field in ('receipt_type', 'related_entity_type', 'related_entity_id', 'receipt_method',
                      'bank_account_id'):
            assert original[field] == payload[field]
        assert original['idempotency_key'] == 'key:' + payload['idempotency_key']
        assert original['receipt_date'][:10] == payload['receipt_date'][:10]
        assert type(original['amount']) in (int, float) and original['amount'] == 50
    assert db.query(Receipt).count() == 1
