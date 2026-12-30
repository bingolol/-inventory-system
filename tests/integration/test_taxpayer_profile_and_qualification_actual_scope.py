"""Ordinary synthetic HTTP identity/qualification evidence and closed-period behavior."""
from datetime import date
import pytest
import models
from helpers import headers, get_account_id
from models_finance import EntityQualificationFact

pytestmark=pytest.mark.integration


def test_confirm_with_actual_basis_appends_and_no_old_rewrite(client,db,fresh_tables):
    aid=get_account_id()
    from services.taxpayer_history import _identity_row
    # Deliberate legacy unconfirmed fact fixture; the actual confirmation endpoint is real.
    prior=_identity_row(aid,'small_scale',date(2026,7,1),basis='旧推断（待确认）',confirmation_status='unconfirmed',is_initial=False)
    db.add(prior);db.commit()
    endpoint=f'/api/accounts/{aid}/taxpayer-identities/{prior.id}/confirm'
    missing=client.post(endpoint,headers=headers(),json={})
    assert missing.status_code==422,missing.text
    confirmed=client.post(endpoint,headers=headers(),json={'basis':'合成真实身份通知证据'})
    assert confirmed.status_code==200,confirmed.text
    new_id=confirmed.json()['record_id']
    assert new_id!=prior.id
    db.expire_all();old=db.get(models.TaxpayerTypeHistory,prior.id);new=db.get(models.TaxpayerTypeHistory,new_id)
    assert old.basis=='旧推断（待确认）' and old.confirmation_status=='unconfirmed' and old.superseded_by_id==new_id
    assert new.basis=='合成真实身份通知证据' and new.confirmation_status=='confirmed' and new.effective_date==old.effective_date


def test_qualification_closed_period_and_profile_reference_do_not_mutate_old_source(client,db,fresh_tables):
    aid=get_account_id()
    # Actual qualification CRUD uses the targeted account route.
    # The test factory supplies the synthetic baseline qualification facts.
    existing=db.query(EntityQualificationFact).filter_by(
        account_id=aid,caliber='prepayment',year=2026,quarter=2).one()
    fid=existing.id
    original=(existing.employee_count,existing.source_file)
    declare=client.post('/api/tax/income-tax-declaration',headers=headers(),json={'period':'2026-Q2',
        'special_business_prepaid':'0','source_evidence':'合成已有原申报快照'})
    assert declare.status_code==200,declare.text
    # Exact paths are confirmed from the real existing route registry.
    path=f'/api/accounts/{aid}/qualification-facts/{fid}'
    rejected=client.delete(path,headers=headers())
    assert rejected.status_code in (409,422),rejected.text
    db.expire_all();old=db.get(EntityQualificationFact,fid)
    assert (old.employee_count,old.source_file)==original
    name=db.get(models.Account,aid).name
    account_endpoint=f'/api/accounts/{aid}'
    other_tier='other' if db.get(models.Account,aid).urban_tax_rate_tier_l3!='other' else 'county'
    tier=client.put(account_endpoint,headers=headers(),json={'name':name,'urban_tax_rate_tier':other_tier})
    assert tier.status_code==422,tier.text
    ref=client.put(account_endpoint,headers=headers(),json={'name':name,'employee_count':77,'total_assets':'10000'})
    assert ref.status_code==200,ref.text
    db.expire_all();assert db.get(EntityQualificationFact,fid).employee_count==original[0]
