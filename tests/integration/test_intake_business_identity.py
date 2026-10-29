"""预演按业务日期判定纳税人身份，身份历史变化使旧预演失效。"""
from datetime import date, datetime

from sqlalchemy import update

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Account, TaxpayerTypeHistory
from services.taxpayer_history import correct_identity_record, record_type_change


def headers(account_id=None):
    return make_headers(operator='user', account_id=account_id or get_account_id())


def create_intake(client, name, account_id=None):
    response = client.post('/api/intakes/upload',
        files={'file': (name, b'%PDF-fictional-identity-' + name.encode(), 'application/pdf')},
        headers=headers(account_id))
    assert response.status_code == 200, response.text
    return response.json()['id']


def save_facts(client, intake_id, changes, revision=0, account_id=None):
    response = client.patch(f'/api/intakes/{intake_id}/business/facts',
        json={'expected_revision': revision, 'changes': changes}, headers=headers(account_id))
    assert response.status_code == 200, response.text
    return response.json()


def expense_intake(client, name, actual_date='2026-09-01', account_id=None):
    intake_id = create_intake(client, name, account_id)
    save_facts(client, intake_id, {
        'business_kind': 'expense', 'purpose': 'expense', 'actual_date': actual_date,
        'delivery_completed': True, 'amount_with_tax': '1300.00', 'tax_amount': '0.00',
        'has_invoice': False, 'expense_category': '房租', 'functional_category': '管理费用',
        'settlement': 'personal', 'settlement_date': actual_date,
        'settlement_amount': '1300.00', 'advancer_name': '虚构垫付人',
    }, account_id=account_id)
    return intake_id


def purchase_intake(client, name, actual_date, account_id=None):
    intake_id = create_intake(client, name, account_id)
    supplier_name = f'虚构身份供应商-{name}'
    supplier_id, _ = api_create_supplier(client, headers(account_id), name=supplier_name)
    product_id, _ = api_create_product(client, headers(account_id), name=f'虚构身份备件-{name}')
    draft = client.patch(f'/api/intakes/{intake_id}', json={
        'invoice_no': name, 'direction': 'in', 'invoice_type': 'special',
        'counterparty_name': supplier_name, 'issue_date': '2026-09-20',
        'tax_rate': '0.13', 'amount_with_tax': '113.00', 'tax_amount': '13.00',
    }, headers=headers(account_id))
    assert draft.status_code == 200, draft.text
    save_facts(client, intake_id, {
        'business_kind': 'purchase', 'purpose': 'materials', 'actual_date': actual_date,
        'delivery_completed': True, 'partner_id': supplier_id,
        'amount_with_tax': '113.00', 'tax_amount': '13.00',
        'input_tax_deducted': True, 'input_tax_deduction_date': '2026-09-21',
        'items': [{'product_id': product_id, 'quantity': 2, 'unit_price': '56.50', 'tax_rate': '0.13'}],
        'settlement': 'unpaid',
    }, account_id=account_id)
    return intake_id


def preview(client, intake_id, account_id=None):
    return client.post(f'/api/intakes/{intake_id}/business/preview', headers=headers(account_id))


def execute(client, intake_id, token, account_id=None):
    return client.post(f'/api/intakes/{intake_id}/business/execute',
        json={'preview_token': token}, headers=headers(account_id))


def baseline_row(db, account_id=None):
    return db.query(TaxpayerTypeHistory).filter_by(
        account_id=account_id or get_account_id()).order_by(TaxpayerTypeHistory.id).first()


class TestPreviewIdentityByActualDate:
    def test_actual_date_before_switch_stays_small_scale_after_switch_allows_deduction(self, client, db):
        account = db.get(Account, get_account_id())
        record_type_change(db, account, 'general',
                           effective_date=date(2026, 10, 1), basis='测试身份切换')
        db.commit()
        intake_id = purchase_intake(client, '身份按日期.pdf', actual_date='2026-09-28')
        blocked = preview(client, intake_id)
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()['status'] == 'failed'
        assert blocked.json()['last_error']['code'] == 'INTAKE_VAT_INVALID'
        save_facts(client, intake_id, {'actual_date': '2026-10-02'}, revision=1)
        allowed = preview(client, intake_id)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()['status'] == 'previewed', allowed.json().get('last_error')
        assert not client.get('/api/purchases', headers=headers()).json()['items']


class TestPreviewBlocksUnconfirmedIdentity:
    def test_unconfirmed_record_blocks_preview_without_business_records(self, client, db):
        intake_id = expense_intake(client, '身份未确认.pdf')
        db.add(TaxpayerTypeHistory(
            account_id=get_account_id(), taxpayer_type_l3='general', effective_period='2026-01',
            effective_date=date(2026, 1, 1), basis='尚未确认', confirmation_status='unconfirmed',
            is_initial=False))
        db.commit()
        response = preview(client, intake_id)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['status'] == 'failed'
        assert data['preview_token'] is None
        assert data['last_error']['code'] == 'TAXPAYER_IDENTITY_UNCONFIRMED'
        assert data['last_error']['data']['reason'] == 'unconfirmed'
        assert data['last_error']['data']['ref_date'] == '2026-09-01'
        assert not client.get('/api/expenses', headers=headers()).json()['items']
        assert not client.get('/api/invoices', headers=headers()).json()['items']
        assert client.get(f'/api/intakes/{intake_id}', headers=headers()).json()['invoice_id'] is None


class TestPreviewBlocksMissingEffectiveDate:
    def test_record_without_effective_date_blocks_preview(self, client, db):
        intake_id = expense_intake(client, '身份缺生效日.pdf')
        db.add(TaxpayerTypeHistory(
            account_id=get_account_id(), taxpayer_type_l3='general', effective_period='2026-01',
            effective_date=None, basis='缺生效日', confirmation_status='confirmed',
            confirmed_at=datetime(2026, 1, 1), is_initial=False))
        db.commit()
        response = preview(client, intake_id)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['status'] == 'failed'
        assert data['last_error']['code'] == 'TAXPAYER_IDENTITY_UNCONFIRMED'
        assert data['last_error']['data']['reason'] == 'missing_effective_date'
        assert not client.get('/api/expenses', headers=headers()).json()['items']


class TestIdentityFieldChangeInvalidatesPreview:
    def test_each_identity_field_change_expires_the_old_preview(self, client, db):
        intake_id = expense_intake(client, '身份字段变更.pdf')
        row = baseline_row(db)
        originals = {
            'effective_date': row.effective_date,
            'basis': row.basis,
            'confirmation_status': row.confirmation_status,
        }
        db.commit()
        for field, value in [('effective_date', date(2019, 1, 1)),
                             ('basis', '改写后的依据'),
                             ('confirmation_status', 'unconfirmed')]:
            ready = preview(client, intake_id)
            assert ready.status_code == 200, ready.text
            assert ready.json()['status'] == 'previewed', ready.json().get('last_error')
            db.execute(update(TaxpayerTypeHistory)
                       .where(TaxpayerTypeHistory.id == row.id).values(**{field: value}))
            db.commit()
            stale = execute(client, intake_id, ready.json()['preview_token'])
            assert stale.status_code == 409, stale.text
            assert stale.json()['error']['code'] == 'INTAKE_PREVIEW_STALE'
            db.execute(update(TaxpayerTypeHistory)
                       .where(TaxpayerTypeHistory.id == row.id).values(**{field: originals[field]}))
            db.commit()
        assert not client.get('/api/expenses', headers=headers()).json()['items']


class TestIdentityCorrectionInvalidatesPreview:
    def test_correction_record_expires_the_old_preview(self, client, db):
        intake_id = expense_intake(client, '身份更正.pdf')
        row = baseline_row(db)
        ready = preview(client, intake_id)
        assert ready.json()['status'] == 'previewed', ready.json().get('last_error')
        correct_identity_record(db, row.id, effective_date=date(2020, 1, 1),
                                taxpayer_type=row.taxpayer_type_l3, basis='更正依据')
        db.commit()
        stale = execute(client, intake_id, ready.json()['preview_token'])
        assert stale.status_code == 409, stale.text
        assert stale.json()['error']['code'] == 'INTAKE_PREVIEW_STALE'
        assert not client.get('/api/expenses', headers=headers()).json()['items']


class TestUnchangedIdentityKeepsPreview:
    def test_preview_remains_executable_when_history_is_unchanged(self, client):
        intake_id = expense_intake(client, '身份未改动.pdf')
        ready = preview(client, intake_id)
        assert ready.json()['status'] == 'previewed', ready.json().get('last_error')
        executed = execute(client, intake_id, ready.json()['preview_token'])
        assert executed.status_code == 200, executed.text
        assert executed.json()['status'] == 'executed', executed.json().get('last_error')
        assert executed.json()['result']['business_type'] == 'expense'
