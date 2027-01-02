"""Synthetic tax-declaration source and per-component correction evidence, never external filing."""
from decimal import Decimal

import pytest

from account_codes import CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE
from helpers import get_account_id, headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, VATDeclaration, SurchargeDeclaration, TaxPaymentRegistration
from utils.period import period_hash

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _vat(client, period, amount, source, day, *, force=False, expected=None):
    return client.post("/api/tax/declare", params={"force": force}, headers=headers(), json={
        "period": period, "taxpayer_type": "small_scale", "declared_vat_l1": amount,
        "declared_at": day, "source_evidence": source,
        **({"expected_current_id": expected, "revision_reason": "合成正式更正"} if expected else {})})


def _surcharge(client, city="7", education="3", local="2", source="合成原附加税通知", day="2026-07-15", *, expected=None, vat_id=None):
    return client.post("/api/tax/surcharge-declaration", headers=headers(), json={
        "period": "2026-Q2", "urban_construction_tax_l1": city, "education_surcharge_l1": education,
        "local_education_surcharge_l1": local, "declared_at": day, "source_evidence": source,
        **({"expected_current_id": expected, "revision_reason": "合成正式更正"} if expected else {}),
        **({"vat_declaration_id": vat_id} if vat_id else {})})


def _surcharge_credit(db):
    db.expire_all()
    moves = db.query(AccountMove).filter_by(source_type="tax_surcharge", source_id=period_hash("2026-Q2", "surcharge"), state="posted").all()
    # Sum real journal lines of both original and reverse moves for three actual payable accounts.
    return {code: sum((Decimal(str(line.credit_l2)) - Decimal(str(line.debit_l2))
                      for line, account in db.query(AccountMoveLine, LedgerAccount).join(
                          LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
                              AccountMoveLine.move_id.in_([m.id for m in moves]), LedgerAccount.code == code)), Decimal(0))
            for code in (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE)}


def test_same_total_surcharge_correction_really_changes_components_and_journal(client, db):
    from tests.integration.test_ledger_identity import _physical_snapshot

    vat = _vat(client, "2026-Q2", "100", "合成VAT原回执编号A", "2026-07-15")
    assert vat.status_code == 200, vat.text
    first = _surcharge(client)
    assert first.status_code == 200, first.text
    assert _surcharge_credit(db) == {CITY_CONSTRUCTION_TAX_PAYABLE: Decimal("7"),
                                    EDUCATION_SURCHARGE_PAYABLE: Decimal("3"),
                                    LOCAL_EDUCATION_SURCHARGE_PAYABLE: Decimal("2")}
    first_id = first.json()['data']['id']
    second = _surcharge(client, city="6", education="4", source="合成更正附加税通知", day="2026-07-16", expected=first_id)
    assert second.status_code == 200, second.text
    row = db.query(SurchargeDeclaration).filter_by(account_id=get_account_id(), period="2026-Q2", is_current=True).one()
    prior = db.get(SurchargeDeclaration, first_id)
    assert not prior.is_current and prior.source_evidence == "合成原附加税通知"
    assert (prior.urban_construction_tax_l1, prior.education_surcharge_l1, prior.local_education_surcharge_l1) == (7, 3, 2)
    assert row.supersedes_id == prior.id
    db.refresh(row)
    assert row.total_l1 == Decimal("12")
    # Equal total must not cause a success response while the individual source values remain old.
    assert (row.urban_construction_tax_l1, row.education_surcharge_l1, row.local_education_surcharge_l1) == (
        Decimal("6"), Decimal("4"), Decimal("2")), (second.json(), row.urban_construction_tax_l1, row.education_surcharge_l1)
    assert _surcharge_credit(db) == {CITY_CONSTRUCTION_TAX_PAYABLE: Decimal("6"),
                                    EDUCATION_SURCHARGE_PAYABLE: Decimal("4"),
                                    LOCAL_EDUCATION_SURCHARGE_PAYABLE: Decimal("2")}
    assert second.json()["data"]["posted"] == "reverse_and_rebuild"
    real_moves = db.query(AccountMove).filter_by(source_type='tax_surcharge').order_by(AccountMove.id).all()
    assert len(real_moves) == 3 and [m.tax_declaration_id for m in real_moves] == [first_id, row.id, row.id]
    assert real_moves[1].reversed_entry_id == real_moves[0].id and real_moves[1].is_reversal and not real_moves[2].is_reversal
    # The generic reversal entry is mounted under /api/finance. It must
    # refuse a tax-linked voucher; checking a nonexistent route cannot establish
    # the refusal or that the original filing and its journal stayed intact.
    before_forbidden_reverse = _physical_snapshot(db.get_bind())
    reverse_wrong = client.post(f'/api/finance/journal/moves/{real_moves[2].id}/reverse', headers=headers())
    assert reverse_wrong.status_code == 422, reverse_wrong.text
    assert reverse_wrong.json()["error"]["code"] == "JOURNAL_REVERSAL_INVALID", reverse_wrong.text
    assert _physical_snapshot(db.get_bind()) == before_forbidden_reverse
    detail=client.get(f'/api/finance/journal/moves/{real_moves[2].id}',headers=headers())
    assert detail.status_code==200 and detail.json()['tax_declaration_id']==row.id and detail.json()['tax_source_status']=='known'
    before_count = db.query(AccountMove).count()
    replay = _surcharge(client, city="6", education="4", source="合成更正附加税通知", day="2026-07-16", expected=first_id)
    assert replay.status_code == 200 and replay.json()['data']['replayed'] is True
    assert replay.json()['data']['id'] == row.id
    conflict = _surcharge(client, city="5", education="5", source="不同更正", expected=first_id)
    assert conflict.status_code == 422, conflict.text
    db.expire_all()
    assert db.query(AccountMove).count() == before_count
    assert db.query(SurchargeDeclaration).count() == 2


def test_vat_force_cannot_destroy_prior_declaration_source_with_live_dependents(client, db):
    old = _vat(client, "2026-Q2", "100", "合成旧申报原件编号VAT-OLD", "2026-07-15")
    assert old.status_code == 200, old.text
    old_id = old.json()["data"]["id"]
    # Make the old Q2 row not the highest ID: replacement cannot accidentally
    # hide the dangling link by SQLite reusing the last deleted primary key.
    newer = _vat(client, "2026-Q3", "50", "合成第三季度申报原件", "2026-10-15")
    assert newer.status_code == 200, newer.text
    assert _surcharge(client).status_code == 200
    pay = client.post("/api/tax/payment-registrations", headers=headers(), json={
        "tax_type": "vat", "tax_period": "2026-Q2", "amount_l1": "100", "declared_amount_l1": "100",
        "source_evidence": "合成原缴款回执", "declared_source_evidence": "合成旧申报原件编号VAT-OLD", "declaration_id": old_id})
    assert pay.status_code == 200, pay.text
    db.expire_all()
    surcharge = db.query(SurchargeDeclaration).filter_by(account_id=get_account_id(), period="2026-Q2").one()
    assert surcharge.vat_declaration_id == old_id
    previous_payment = db.query(TaxPaymentRegistration).filter_by(account_id=get_account_id(), tax_period="2026-Q2").one()
    before_payment = (previous_payment.id, previous_payment.amount_l1, previous_payment.declared_source_evidence)
    corrected = _vat(client, "2026-Q2", "120", "合成新订正回执VAT-NEW", "2026-07-16", force=True, expected=old_id)
    db.expire_all()
    prior = db.get(VATDeclaration, old_id)
    assert corrected.status_code == 200, corrected.text
    new_id = corrected.json()['data']['id']
    assert prior is not None and prior.source_evidence == "合成旧申报原件编号VAT-OLD"
    assert prior.declared_vat_l1 == 100 and not prior.is_current
    current = db.get(VATDeclaration, new_id)
    assert current.is_current and current.supersedes_id == old_id and current.declared_vat_l1 == 120
    surcharge = db.query(SurchargeDeclaration).filter_by(account_id=get_account_id(), period="2026-Q2", is_current=True).one()
    assert surcharge.vat_declaration_id == old_id
    listed = client.get('/api/tax/declarations', headers=headers()).json()
    q2 = [row for row in listed if row['period'] == '2026-Q2']
    assert len(q2) == 1 and q2[0]['id'] == new_id and q2[0]['surcharge_basis_review_required'] is True
    history = client.get('/api/tax/declaration-versions', params={'period': '2026-Q2', 'tax_type': 'vat'}, headers=headers())
    assert history.status_code == 200, history.text
    assert [row['id'] for row in history.json()] == [old_id, new_id]
    assert history.json()[0]['source_evidence'] == '合成旧申报原件编号VAT-OLD'
    status = client.get('/api/tax/declaration-status', params={'period': '2026-Q2', 'tax_type': 'vat'}, headers=headers())
    assert status.status_code == 200, status.text
    assert status.json()[0]['basis_review_required'] is True and status.json()[0]['remaining_amount'] is None
    current_payment = db.query(TaxPaymentRegistration).filter_by(account_id=get_account_id(), tax_period="2026-Q2").one()
    assert (current_payment.id, current_payment.amount_l1, current_payment.declared_source_evidence) == before_payment
    assert current_payment.declaration_id == old_id
    old_surcharge_id = surcharge.id
    ambiguous = _surcharge(client, source='合成复核附加原据', expected=old_surcharge_id)
    assert ambiguous.status_code == 422, ambiguous.text
    new_basis = _surcharge(client, source='已重新核实新VAT附加回执', expected=old_surcharge_id, vat_id=new_id)
    assert new_basis.status_code == 200, new_basis.text
    assert new_basis.json()['data']['posted'] == 'no_change'
    db.expire_all()
    assert db.get(SurchargeDeclaration, old_surcharge_id).vat_declaration_id == old_id
    new_surcharge = db.query(SurchargeDeclaration).filter_by(account_id=get_account_id(), period='2026-Q2', is_current=True).one()
    assert new_surcharge.vat_declaration_id == new_id and new_surcharge.vat_payable_l1 == 120


def test_income_tax_force_keeps_exact_prior_source(client, db):
    from models_finance import IncomeTaxDeclaration
    from tests.integration.test_ledger_identity import _physical_snapshot
    def declare(period, actual, source, *, force=False, expected=None):
        return client.post('/api/tax/income-tax-declaration', params={'force': force}, headers=headers(), json={
            'period': period, 'actual_tax_payable': actual, 'declared_prepaid_cumulative': '0',
            'tax_supplement': actual, 'reduction_amount': '0', 'special_business_prepaid': '0',
            'source_evidence': source, 'declared_at': '2026-07-15',
            **({'expected_current_id': expected, 'revision_reason': '合成所得税订正'} if expected else {})})
    first = declare('2026-Q2', '100', '合成所得税原申报回执I1')
    assert first.status_code == 200, first.text
    first_data = first.json()['data']
    old_id = first_data['declaration']['id']
    assert first_data['id'] == old_id
    before_duplicate = _physical_snapshot(db.get_bind())
    duplicate = declare('2026-Q2', '100', '合成所得税原申报回执I1')
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()['error']['code'] == 'DECLARATION_OVERRIDE_CONFIRM_REQUIRED'
    assert _physical_snapshot(db.get_bind()) == before_duplicate
    second = declare('2026-Q3', '50', '合成另一属期I2')
    assert second.status_code == 200, second.text
    result = declare('2026-Q2', '120', '合成新的更正回执I3', force=True, expected=old_id)
    assert result.status_code == 200, result.text
    db.expire_all()
    old = db.get(IncomeTaxDeclaration, old_id)
    assert old is not None and old.actual_tax_payable_l1 == 100 and old.source_evidence == '合成所得税原申报回执I1'
    current = db.query(IncomeTaxDeclaration).filter_by(account_id=get_account_id(), period='2026-Q2', is_current=True).one()
    assert current.actual_tax_payable_l1 == 120 and current.supersedes_id == old.id and not old.is_current
    assert result.json()['data']['id'] == result.json()['data']['declaration']['id'] == current.id
    before_retry = _physical_snapshot(db.get_bind())
    retry = declare('2026-Q2', '120', '合成新的更正回执I3', force=True, expected=old_id)
    assert retry.status_code == 200, retry.text
    retry_data = retry.json()['data']
    assert retry_data['replayed'] is True
    assert retry_data['id'] == retry_data['declaration']['id'] == current.id
    assert _physical_snapshot(db.get_bind()) == before_retry
    conflict = declare('2026-Q2', '121', '合成不同更正回执', force=True, expected=old_id)
    assert conflict.status_code == 422, conflict.text
    assert conflict.json()['error']['code'] == 'VALIDATION_ERROR'
    assert _physical_snapshot(db.get_bind()) == before_retry
    history = client.get('/api/tax/declaration-versions',
                         params={'period': '2026-Q2', 'tax_type': 'income_tax'}, headers=headers())
    assert history.status_code == 200, history.text
    assert [row['id'] for row in history.json()] == [old_id, current.id]
    assert _physical_snapshot(db.get_bind()) == before_retry


def test_general_vat_force_keeps_active_unpaid_transfer(client, db):
    # Declaration API is real; use a minimal synthetic source invoice seed, as in
    # existing declaration segment tests. This does not exercise invoice creation.
    from datetime import date, datetime
    import models
    from account_codes import VAT_UNPAID
    from services.taxpayer_history import record_type_change
    account = db.get(models.Account, get_account_id())
    record_type_change(db, account, 'general', effective_date=date(2026, 6, 17), basis='合成一般纳税人有效期证明')
    db.add(models.Invoice(account_id=get_account_id(), invoice_no='SYNTHVAT-1', direction='out',
        invoice_type='ordinary', tax_rate_l1=Decimal('0.06'), amount_without_tax_l1=Decimal('1000'),
        tax_amount_l1=Decimal('60'), amount_with_tax_l1=Decimal('1060'),
        issue_date_l1=datetime(2026, 6, 20), counterparty_name='合成客户', seller_name='合成账本',
        buyer_name='合成客户', certification_status_l3='n_a', change_type_l1='normal',
        is_red_invoice=False, review_status_l1='not_required'))
    db.commit()
    def declare(force=False, expected=None):
        return client.post('/api/tax/declare', params={'force': force}, headers=headers(), json={
            'period': '2026-06', 'taxpayer_type': 'general', 'declared_vat_l1': '60',
            'declared_at': '2026-07-15', 'source_evidence': '合成原回执' if not force else '合成更正回执',
            **({'expected_current_id': expected, 'revision_reason': '合成正式更正'} if expected else {})})
    def transfer_net():
        db.expire_all()
        return sum((Decimal(str(line.credit_l2)) - Decimal(str(line.debit_l2))
            for line, move, _account in db.query(AccountMoveLine, AccountMove, LedgerAccount).join(
                AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
                LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
                    AccountMove.source_type == 'vat_transfer_out',
                    AccountMove.source_id == period_hash('2026-06', 'vat_xfer'),
                    AccountMove.state == 'posted', LedgerAccount.code == VAT_UNPAID)), Decimal(0))
    first = declare()
    assert first.status_code == 200, first.text
    assert first.json()['data']['vat_payable_l1'] == 60
    assert transfer_net() == Decimal('60')
    before_count = db.query(AccountMove).count()
    second = declare(force=True, expected=first.json()['data']['id'])
    assert second.status_code == 200, second.text
    assert transfer_net() == Decimal('60'), (second.json(), transfer_net())
    assert db.query(AccountMove).count() == before_count
    # A verified synthetic certified input fact takes the payable target to zero;
    # positive original must be reversed exactly once, no invented negative voucher.
    db.add(models.Invoice(account_id=get_account_id(), invoice_no='SYNTHVAT-IN-1', direction='in',
        invoice_type='special', tax_rate_l1=Decimal('0.13'), amount_without_tax_l1=Decimal('1000'),
        tax_amount_l1=Decimal('130'), amount_with_tax_l1=Decimal('1130'),
        issue_date_l1=datetime(2026, 6, 22), counterparty_name='合成供应商', seller_name='合成供应商',
        buyer_name='合成账本', certification_status_l3='certified', certification_date_l3=datetime(2026,6,23),
        change_type_l1='normal', is_red_invoice=False, review_status_l1='not_required'))
    db.commit()
    lower = client.post('/api/tax/declare', params={'force':True}, headers=headers(), json={
        'period':'2026-06', 'taxpayer_type':'general', 'declared_vat_l1':'0', 'declared_at':'2026-07-17',
        'source_evidence':'合成实际零应纳更正回执', 'expected_current_id':second.json()['data']['id'],
        'revision_reason':'合成已核实进项变更'})
    assert lower.status_code == 200, lower.text
    assert lower.json()['data']['vat_payable_l1'] == 0
    assert transfer_net() == 0
    assert db.query(AccountMove).count() == before_count + 1


def test_concurrent_corrections_with_same_original_cannot_replace_a_newer_fact(client, db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    first = _vat(client, '2026-Q2', '100', '合成首次', '2026-07-15')
    assert first.status_code == 200, first.text
    old_id = first.json()['data']['id']
    barrier = Barrier(2)
    def correct(amount):
        barrier.wait(timeout=5)
        return _vat(client, '2026-Q2', amount, f'合成新回执-{amount}', '2026-07-16', force=True, expected=old_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(correct, amount) for amount in ('120','130')]
        responses = [item.result(timeout=20) for item in futures]
    assert sorted(response.status_code for response in responses) == [200,422], [response.text for response in responses]
    db.expire_all()
    rows = db.query(VATDeclaration).filter_by(account_id=get_account_id(), period='2026-Q2').order_by(VATDeclaration.id).all()
    assert len(rows) == 2 and rows[0].id == old_id and rows[0].declared_vat_l1 == 100
    assert not rows[0].is_current and rows[1].is_current and rows[1].supersedes_id == old_id
    assert rows[1].declared_vat_l1 in (120,130)
    chosen = rows[1]
    replay = _vat(client, '2026-Q2', str(chosen.declared_vat_l1.normalize()), chosen.source_evidence,
                  '2026-07-16', force=True, expected=old_id)
    # Normalize decimal formatting, but retain exactly the original source string.
    assert replay.status_code == 200 and replay.json()['data']['replayed'] is True, replay.text
    subsequent = _vat(client, '2026-Q2', '140', '合成又一次正式更正', '2026-07-17', force=True, expected=chosen.id)
    assert subsequent.status_code == 200, subsequent.text
    old_replay = _vat(client, '2026-Q2', str(chosen.declared_vat_l1.normalize()), chosen.source_evidence,
                      '2026-07-16', force=True, expected=old_id)
    assert old_replay.status_code == 200 and old_replay.json()['data']['state'] == 'historical'
    assert old_replay.json()['data']['id'] == chosen.id and not old_replay.json()['data']['is_current']


def test_closed_period_money_change_rejected_but_original_evidence_can_be_read(client, db):
    import models
    vat = _vat(client, '2026-Q2', '100', '合成VAT原件', '2026-07-15')
    assert vat.status_code == 200, vat.text
    first = _surcharge(client)
    assert first.status_code == 200, first.text
    current_id = first.json()['data']['id']
    closed = client.post('/api/finance/month-close', headers=headers(), json={'period':'2026-06', 'require_confirm':True})
    assert closed.status_code == 200, closed.text
    db.expire_all()
    before = (db.query(SurchargeDeclaration).count(), db.query(AccountMove).count(), db.query(models.OperationLog).count())
    rejected = _surcharge(client, city='6', education='4', expected=current_id, source='合成改历史凭证不允许')
    assert rejected.status_code == 409 and rejected.json()['error']['code'] == 'PERIOD_CLOSED', rejected.text
    db.expire_all()
    assert (db.query(SurchargeDeclaration).count(), db.query(AccountMove).count(), db.query(models.OperationLog).count()) == before
    assert _surcharge_credit(db) == {CITY_CONSTRUCTION_TAX_PAYABLE: 7, EDUCATION_SURCHARGE_PAYABLE: 3, LOCAL_EDUCATION_SURCHARGE_PAYABLE: 2}
    original = client.get('/api/tax/declaration-versions', params={'tax_type':'surcharge','period':'2026-Q2'}, headers=headers())
    assert original.status_code == 200 and original.json()[0]['is_current'] is True


def test_declared_negative_income_tax_refund_fact_stays_nonposting(client, db):
    from models_finance import IncomeTaxDeclaration
    before = db.query(AccountMove).count()
    response = client.post('/api/tax/income-tax-declaration', headers=headers(), json={
        'period':'2026-Q2', 'actual_tax_payable':'100', 'declared_prepaid_cumulative':'120',
        'tax_supplement':'-20', 'reduction_amount':'0', 'special_business_prepaid':'0',
        'source_evidence':'合成官方应退表', 'declared_at':'2026-07-15'})
    assert response.status_code == 200, response.text
    db.expire_all()
    row = db.query(IncomeTaxDeclaration).filter_by(account_id=get_account_id(), period='2026-Q2',is_current=True).one()
    assert row.tax_supplement_l1 == -20 and row.source_evidence == '合成官方应退表'
    assert db.query(AccountMove).count() == before


def test_closed_first_surcharge_does_not_post_and_explicit_evidence_is_possible(client, db):
    from models_tax_evidence import HistoricalTaxEvidence
    close = client.post('/api/finance/month-close', headers=headers(), json={'period':'2026-06','require_confirm':True})
    assert close.status_code == 200, close.text
    vat = _vat(client, '2026-Q2', '100', '合成实际VAT回执', '2026-07-15')
    assert vat.status_code == 200, vat.text
    before = db.query(AccountMove).count()
    first = _surcharge(client)
    assert first.status_code == 409 and first.json()['error']['code'] == 'PERIOD_CLOSED', first.text
    db.expire_all()
    assert db.query(SurchargeDeclaration).count() == 0
    assert db.query(AccountMove).count() == before
    proof = []
    for name, amount, position in (('城市维护建设税','7','1'),('教育费附加','3','2'),('地方教育附加','2','3')):
        evidence = client.post('/api/historical-tax-evidence', headers=headers(), json={
            'record_type':'declaration','tax_name':name,'period_start':'2026-04-01','period_end':'2026-06-30',
            'amount':amount,'reported_date':'2026-07-15','source_reference':'合成独立附加税回执','source_position':position,
            'verification_status':'verified'})
        assert evidence.status_code in (200,201), evidence.text
        proof.append(name)
    db.expire_all()
    assert db.query(HistoricalTaxEvidence).count() == 3 and len(proof) == 3
    assert db.query(SurchargeDeclaration).count() == 0 and db.query(AccountMove).count() == before
