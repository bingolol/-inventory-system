"""Synthetic actual-source contract: ordinary evidence supplement is not silent correction."""
from decimal import Decimal
import pytest
import models
from helpers import headers, get_account_id
from models_finance import TaxPaymentRegistration, AccountMove, VATDeclaration

pytestmark=pytest.mark.integration


def _vat(client,amount,source,expected=None):
    data={'period':'2026-Q2','taxpayer_type':'small_scale','declared_vat_l1':amount,'declared_at':'2026-07-15','source_evidence':source}
    if expected:data.update(expected_current_id=expected,revision_reason='合成正式更正')
    return client.post('/api/tax/declare',params={'force':bool(expected)},headers=headers(),json=data)


def test_original_registration_retry_and_missing_only_correction(client,db,fresh_tables):
    vat=_vat(client,'100','合成VAT原件')
    assert vat.status_code==200,vat.text
    vid=vat.json()['data']['id']
    data={'tax_type':'vat','tax_period':'2026-Q2','amount_l1':'100','idempotency_key':'synthetic-tax-registration','source_evidence':'合成缴款原件'}
    first=client.post('/api/tax/payment-registrations',headers=headers(),json=data)
    assert first.status_code==200,first.text
    rid=first.json()['data']['id']; endpoint=f'/api/tax/payment-registrations/{rid}'
    supplement=client.patch(endpoint,headers=headers(),json={'declaration_id':vid,'declared_amount_l1':'100','declared_source_evidence':'合成VAT原件','declared_date':'2026-07-15',
        'tax_office_query_date_l1':'2026-07-16','personal_payment_date_l1':'2026-07-16','payer_name_l1':'合成付款人'})
    assert supplement.status_code==200,supplement.text
    replay=client.post('/api/tax/payment-registrations',headers=headers(),json=data)
    assert replay.status_code==200 and replay.json()['data']['idempotent_replay'],replay.text
    assert replay.json()['data']['id']==rid
    changed=client.patch(endpoint,headers=headers(),json={'source_evidence':'不应替换原实际回执'})
    assert changed.status_code==422,changed.text
    db.expire_all();row=db.get(TaxPaymentRegistration,rid)
    assert row.source_evidence=='合成缴款原件' and row.declaration_id==vid and row.declared_amount_l1==Decimal('100')
    assert db.query(TaxPaymentRegistration).filter_by(account_id=get_account_id()).count()==1
    before=(db.query(models.Payment).count(),db.query(AccountMove).count())
    revised=_vat(client,'120','合成VAT新更正',vid)
    assert revised.status_code==200,revised.text
    active=db.get(VATDeclaration,revised.json()['data']['id']);assert active.is_current and active.supersedes_id==vid
    convert=client.post(f'{endpoint}/convert',headers=headers(),json={})
    assert convert.status_code==422,convert.text
    db.expire_all();assert (db.query(models.Payment).count(),db.query(AccountMove).count())==before
    assert db.get(TaxPaymentRegistration,rid).declaration_id==vid
