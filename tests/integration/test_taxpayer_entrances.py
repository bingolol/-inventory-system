"""账本入口：创建账本写已确认基线，改类型必须带生效日期和依据。"""
from datetime import date

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import make_headers, get_account_id
from services.taxpayer_history import resolve_identity_record


def headers():
    return make_headers(operator='user', account_id=get_account_id())


def _history(db, account_id):
    return db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).order_by(
        models.TaxpayerTypeHistory.effective_date,
        models.TaxpayerTypeHistory.id).all()


class TestAccountCreation:
    def test_create_account_writes_confirmed_baseline_with_given_date(self, client, db):
        created = client.post('/api/accounts', json={
            'name': '虚构重建账本', 'code': 'REBUILD-BASELINE',
            'initial_effective_date': '2025-12-01'}, headers=headers())
        assert created.status_code == 200, created.text
        account = db.query(models.Account).filter_by(code='REBUILD-BASELINE').one()
        row = _history(db, account.id)[0]
        assert row.effective_date == date(2025, 12, 1)
        assert row.confirmation_status == 'confirmed'
        assert row.basis == '账本创建'
        assert resolve_identity_record(db, account, date(2025, 12, 12))['taxpayer_type_l3'] == 'small_scale'

    def test_create_account_without_date_uses_baseline(self, client, db):
        created = client.post('/api/accounts', json={
            'name': '虚构默认账本', 'code': 'CREATED-TODAY'}, headers=headers())
        assert created.status_code == 200, created.text
        account = db.query(models.Account).filter_by(code='CREATED-TODAY').one()
        row = _history(db, account.id)[0]
        # 默认取身份历史基线，而不是建账当天，否则历史业务会被判早于基线
        assert row.effective_date == date(2025, 12, 1)
        assert row.confirmation_status == 'confirmed'


class TestAccountTypeUpdate:
    def test_update_type_requires_effective_date_and_basis(self, client, db):
        account_id = get_account_id()
        before = [(row.id, row.taxpayer_type_l3, row.effective_date, row.basis)
                  for row in _history(db, account_id)]
        cases = [
            ({'name': '虚构改名', 'taxpayer_type': 'general'}, '生效日期'),
            ({'name': '虚构改名', 'taxpayer_type': 'general', 'effective_date': '2026-06-17'}, '依据'),
            ({'name': '虚构改名', 'taxpayer_type': 'general', 'basis': '一般纳税人登记通知书'}, '生效日期'),
        ]
        for payload, missing in cases:
            response = client.put(f'/api/accounts/{account_id}', json=payload, headers=headers())
            assert response.status_code == 422, response.text
            message = response.json()['error']['message']
            assert '修改纳税人类型必须提供生效日期和依据' in message
            assert missing in message
        after = [(row.id, row.taxpayer_type_l3, row.effective_date, row.basis)
                 for row in _history(db, account_id)]
        assert after == before
        assert db.get(models.Account, account_id).taxpayer_type_l3 == 'small_scale'

    def test_update_type_appends_confirmed_record_without_rewriting_old(self, client, db):
        account_id = get_account_id()
        before = _history(db, account_id)
        assert before and before[0].is_initial
        response = client.put(f'/api/accounts/{account_id}', json={
            'name': '虚构一般纳税人', 'taxpayer_type': 'general',
            'effective_date': '2026-06-17', 'basis': '一般纳税人登记通知书'}, headers=headers())
        assert response.status_code == 200, response.text
        rows = _history(db, account_id)
        assert len(rows) == len(before) + 1
        for old, current in zip(before, rows):
            assert (current.id, current.taxpayer_type_l3, current.effective_date,
                    current.basis, current.confirmation_status) == (
                old.id, old.taxpayer_type_l3, old.effective_date,
                old.basis, old.confirmation_status)
        change = rows[-1]
        assert change.taxpayer_type_l3 == 'general'
        assert change.effective_date == date(2026, 6, 17)
        assert change.basis == '一般纳税人登记通知书'
        assert change.confirmation_status == 'confirmed'
        assert change.confirmed_at is not None
        assert db.get(models.Account, account_id).taxpayer_type_l3 == 'general'

    def test_update_same_type_with_date_is_ignored(self, client, db):
        account_id = get_account_id()
        current_type = db.get(models.Account, account_id).taxpayer_type_l3
        before = _history(db, account_id)
        response = client.put(f'/api/accounts/{account_id}', json={
            'name': '虚构改名', 'taxpayer_type': current_type,
            'effective_date': '2027-01-01', 'basis': '未变更'}, headers=headers())
        assert response.status_code == 200, response.text
        assert len(_history(db, account_id)) == len(before)


class TestAssistantSwitch:
    def _select_account(self):
        from mcp_server import tools
        identity = tools.get_connection_context({})['identity']
        tools.set_current_account({'account_id': get_account_id(),
                                   'instance_id': identity['instance_id']})
        return tools

    def test_legacy_month_argument_is_rejected(self):
        tools = self._select_account()
        with pytest.raises(BusinessError) as failure:
            tools.TOOL_HANDLERS['switch_taxpayer_type'](
                {'taxpayer_type': 'general', 'effective_period': '2026-06'})
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert 'effective_date' in failure.value.message

    def test_month_only_date_is_rejected_without_guessing_first_day(self):
        tools = self._select_account()
        for value in ('2026-06', '2026-6'):
            with pytest.raises(BusinessError) as failure:
                tools.TOOL_HANDLERS['switch_taxpayer_type'](
                    {'taxpayer_type': 'general', 'effective_date': value})
            assert failure.value.code is ErrorCode.VALIDATION_ERROR
            assert 'YYYY-MM-DD' in failure.value.message

    def test_dry_run_echoes_full_effective_date(self):
        tools = self._select_account()
        result = tools.TOOL_HANDLERS['switch_taxpayer_type'](
            {'taxpayer_type': 'general', 'effective_date': '2026-06-17', 'dry_run': True})
        assert result['ok'] is True
        assert result['dry_run'] is True
        assert result['effective_date'] == '2026-06-17'
        assert '2026-06-17' in result['accounting_hint']

    def test_switch_records_confirmed_change_on_given_day(self, client, db):
        tools = self._select_account()
        result = tools.TOOL_HANDLERS['switch_taxpayer_type'](
            {'taxpayer_type': 'general', 'effective_date': '2026-06-17'})
        assert result['ok'] is True, result
        rows = _history(db, get_account_id())
        assert rows[-1].taxpayer_type_l3 == 'general'
        assert rows[-1].effective_date == date(2026, 6, 17)
        assert rows[-1].confirmation_status == 'confirmed'
