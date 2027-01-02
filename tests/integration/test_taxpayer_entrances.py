"""账本入口：创建账本写已确认基线，改类型必须带生效日期和依据。"""
from datetime import date, timedelta

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id
from tests.helpers import headers
from services.taxpayer_history import resolve_identity_record




def _history(db, account_id):
    return db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).order_by(
        models.TaxpayerTypeHistory.effective_date,
        models.TaxpayerTypeHistory.id).all()


class TestAccountCreation:
    def test_create_account_writes_confirmed_baseline_with_given_date(self, client, db):
        created = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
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
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构默认账本', 'code': 'CREATED-TODAY'}, headers=headers())
        assert created.status_code == 200, created.text
        account = db.query(models.Account).filter_by(code='CREATED-TODAY').one()
        row = _history(db, account.id)[0]
        # 默认取身份历史基线，而不是建账当天，否则历史业务会被判早于基线
        assert row.effective_date == date(2025, 12, 1)
        assert row.confirmation_status == 'confirmed'

    def test_create_account_rejects_future_initial_effective_date(self, client, db):
        # 基线写未来会把整本账落进 before_baseline；判定与服务侧
        # record_type_change/correct_identity_record 同一入口、同一错误形态。
        tomorrow = date.today() + timedelta(days=1)
        created = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构未来基线账本', 'code': 'FUTURE-BASELINE',
            'initial_effective_date': tomorrow.isoformat()}, headers=headers())
        assert created.status_code == 422, created.text
        error = created.json()['error']
        assert error['code'] == 'VALIDATION_ERROR'
        assert '初始身份生效日期不能晚于今天' in error['message']
        db.expire_all()
        assert db.query(models.Account).filter_by(code='FUTURE-BASELINE').first() is None

    def test_create_account_allows_today_initial_effective_date(self, client, db):
        today = date.today()
        created = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构当日基线账本', 'code': 'TODAY-BASELINE',
            'initial_effective_date': today.isoformat()}, headers=headers())
        assert created.status_code == 200, created.text
        account = db.query(models.Account).filter_by(code='TODAY-BASELINE').one()
        row = _history(db, account.id)[0]
        assert row.effective_date == today
        assert row.confirmation_status == 'confirmed'

    def test_accounts_collection_lists_written_account_with_fields(self, client, db):
        """GET /api/accounts 集合端点：写入的账本必须带字段原样读回（#201 Step 4 接管）。

        这条从半年业务模拟的 TestSystemHealth::test_accounts_list 接管：原用例只断
        `len(accounts) >= 1`，而 conftest 的 class 级 _reset_db 之后
        factories.ensure_default_account 必建一条默认账本，所以它恒真；更要紧的是
        全仓 25 处 /api/accounts 访问点**全是 POST**，集合 GET 在 Python 层只有它
        （AST 扫描 tests/**/*.py 的调用首参核实），删掉就等于整个后端端点无人访问。
        改成写一次、再从集合里把它捞回来逐字段核对，端点退化（改名、序列化炸、
        少字段）才会真的红。
        """
        created = client.post('/api/accounts', json={
            "type": 'company',
            'name': '虚构集合回读账本', 'code': 'COLLECTION-READBACK',
            'taxpayer_type': 'general',
            'urban_tax_rate_tier': 'county'}, headers=headers())
        assert created.status_code == 200, created.text
        new_id = created.json()['id']

        resp = client.get('/api/accounts', headers=headers())
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert isinstance(rows, list), f"集合端点应返回数组，实际 {type(rows)}"

        # 默认账本必须在列表里（不是「有内容」，而是点名那一条）
        assert get_account_id() in {row['id'] for row in rows}, \
            f"默认账本 {get_account_id()} 未出现在 /api/accounts：{rows}"

        # 刚写入的账本从集合端点读回，三个口径字段都要对得上
        mine = [row for row in rows if row['id'] == new_id]
        assert len(mine) == 1, f"新账本应出现且仅出现一次，实际 {mine}"
        row = mine[0]
        assert row['code'] == 'COLLECTION-READBACK'
        assert row['name'] == '虚构集合回读账本'
        assert row['taxpayer_type'] == 'general', row
        assert row['urban_tax_rate_tier'] == 'county', row

        # 契约形状：AccountOut 的字段一个都不能少（schemas/account.py）；
        # 个体工商户的征收方式与申报周期对非个体户账本为空，字段本身必须出现；
        # GT-D10 起新增小型微利两项法定条件 employee_count / total_assets
        for row in rows:
            assert set(row) == {'id', 'name', 'type', 'code',
                                'taxpayer_type', 'urban_tax_rate_tier',
                                'income_tax_method', 'vat_filing_cycle',
                                'employee_count', 'total_assets', 'created_at',
                                'ledger_uid', 'lifecycle_state', 'lifecycle_revision',
                                'membership_generation', 'membership_header_required'}, row
            actual = db.get(models.Account, row['id'])
            assert actual is not None
            assert row['ledger_uid'] == actual.ledger_uid
            assert row['lifecycle_state'] == actual.lifecycle_state
            assert row['lifecycle_revision'] == actual.lifecycle_revision
            assert row['membership_generation'] == 'workspace_admin'
            assert row['membership_header_required'] is False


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
            'effective_date': (date.today() + timedelta(days=30)).isoformat(),
            'basis': '未变更'}, headers=headers())
        assert response.status_code == 200, response.text
        assert len(_history(db, account_id)) == len(before)


class TestIdentityCorrectionApi:
    def test_correction_appends_record_and_is_account_scoped(self, client, db):
        account_id = get_account_id()
        changed = client.put(f'/api/accounts/{account_id}', json={
            'name': '虚构更正账本', 'taxpayer_type': 'general',
            'effective_date': '2026-06-17', 'basis': '一般纳税人登记通知书'}, headers=headers())
        assert changed.status_code == 200, changed.text
        change = _history(db, account_id)[-1]
        other_id = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构其他账本', 'code': 'CORRECTION-OTHER'}, headers=headers()).json()['id']
        payload = {'effective_date': '2026-06-20', 'taxpayer_type': 'small_scale',
                   'basis': '登记表更正到 6/20'}

        # Wrong ledger header is stopped before the record lookup. With the
        # correct target ledger authenticated, a foreign original must still fail.
        before = [(row.id, row.superseded_by_id) for row in _history(db, account_id)]
        stale = client.post(f'/api/accounts/{other_id}/taxpayer-identities/{change.id}/correction',
                            json=payload, headers=headers())
        assert stale.status_code == 409 and stale.json()['error']['code'] == 'LEDGER_IDENTITY_MISMATCH', stale.text
        cross = client.post(
            f'/api/accounts/{other_id}/taxpayer-identities/{change.id}/correction',
            json=payload, headers=headers(other_id))
        assert cross.status_code == 422, cross.text
        assert cross.json()['error']['code'] == 'VALIDATION_ERROR', cross.text
        assert '身份记录不存在' in cross.json()['error']['message']
        db.expire_all()
        assert [(row.id, row.superseded_by_id) for row in _history(db, account_id)] == before

        corrected = client.post(
            f'/api/accounts/{account_id}/taxpayer-identities/{change.id}/correction',
            json=payload, headers=headers())
        assert corrected.status_code == 200, corrected.text
        body = corrected.json()
        assert body['superseded_record_id'] == change.id
        assert body['account_id'] == account_id
        assert body['taxpayer_type'] == 'small_scale'
        assert body['effective_date'] == '2026-06-20'
        db.expire_all()
        rows = _history(db, account_id)
        assert rows[-1].id == body['correction_id']
        assert next(row for row in rows if row.id == change.id).superseded_by_id == body['correction_id']
        assert resolve_identity_record(
            db, db.get(models.Account, account_id), date(2026, 6, 20))['record_id'] == body['correction_id']
        log = db.query(models.OperationLog).filter_by(
            account_id=account_id, entity_type='taxpayer_identity_history',
            entity_id=body['correction_id']).first()
        assert log is not None and log.operation == 'update'

    def test_correction_requires_date_type_and_basis(self, client, db):
        record = _history(db, get_account_id())[0]
        path = f'/api/accounts/{get_account_id()}/taxpayer-identities/{record.id}/correction'
        missing_date = client.post(path, json={'taxpayer_type': 'general', 'basis': '更正'}, headers=headers())
        assert missing_date.status_code == 422, missing_date.text
        blank_basis = client.post(path, json={
            'effective_date': '2025-12-01', 'taxpayer_type': 'general', 'basis': '  '}, headers=headers())
        assert blank_basis.status_code == 422, blank_basis.text
        assert '生效日期和依据' in blank_basis.json()['error']['message']
        assert _history(db, get_account_id())[0].id == record.id


def _add_unconfirmed(db, account_id, *, effective_date=date(2026, 6, 17),
                     taxpayer_type='general', basis='推断基线'):
    row = models.TaxpayerTypeHistory(
        account_id=account_id, taxpayer_type_l3=taxpayer_type,
        effective_period=effective_date.strftime('%Y-%m'),
        effective_date=effective_date, basis=basis,
        confirmation_status='unconfirmed', is_initial=False)
    db.add(row)
    db.commit()
    return row


class TestIdentityListApi:
    def test_lists_all_records_with_audit_fields_and_account_scope(self, client, db):
        account_id = get_account_id()
        pending = _add_unconfirmed(db, account_id)
        changed = client.put(f'/api/accounts/{account_id}', json={
            'name': '虚构列表账本', 'taxpayer_type': 'general',
            'effective_date': '2026-06-20', 'basis': '一般纳税人登记通知书'}, headers=headers())
        assert changed.status_code == 200, changed.text
        record = _history(db, account_id)[-1]
        corrected = client.post(
            f'/api/accounts/{account_id}/taxpayer-identities/{record.id}/correction',
            json={'effective_date': '2026-06-21', 'taxpayer_type': 'general',
                  'basis': '登记日期更正'}, headers=headers())
        assert corrected.status_code == 200, corrected.text
        other_id = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构隔离账本', 'code': 'IDENTITY-LIST-OTHER'}, headers=headers()).json()['id']
        other_row = _add_unconfirmed(db, other_id, effective_date=date(2026, 1, 1),
                                     taxpayer_type='small_scale')

        response = client.get(
            f'/api/accounts/{account_id}/taxpayer-identities', headers=headers())
        assert response.status_code == 200, response.text
        body = response.json()
        assert [item['id'] for item in body] == [row.id for row in _history(db, account_id)]
        assert other_row.id not in [item['id'] for item in body]
        pending_item = next(item for item in body if item['id'] == pending.id)
        assert pending_item == {
            'id': pending.id,
            'taxpayer_type': 'general',
            'effective_date': '2026-06-17',
            'effective_period': '2026-06',
            'basis': '推断基线',
            'confirmation_status': 'unconfirmed',
            'confirmed_at': None,
            'is_initial': False,
            'superseded_by_id': None,
        }
        assert any(item['confirmation_status'] == 'unconfirmed' for item in body)
        assert any(item['superseded_by_id'] is not None for item in body)

    def test_unknown_account_returns_not_found(self, client, db):
        """Missing domain record is 404; public reads first require exact ledger authority."""
        from ledger_identity import LEDGER_UID_HEADER
        from services.taxpayer_history import list_identity_records

        account_id = get_account_id()
        unknown_id = 999999
        assert db.get(models.Account, unknown_id) is None
        selected = db.get(models.Account, account_id)
        uid = selected.ledger_uid
        assert uid
        other = client.post('/api/accounts', json={
            'type': 'company', 'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
            'name': '虚构错选账本', 'code': 'IDENTITY-LIST-WRONG-SCOPE'}, headers=headers())
        assert other.status_code == 200, other.text
        other_id = other.json()['id']
        assert other_id != account_id
        _prepare_confirmation_session(client, account_id)
        before = _confirmation_snapshot(db)

        # The internal domain lookup retains its precise missing-record error.
        with pytest.raises(BusinessError) as missing:
            list_identity_records(db, unknown_id)
        assert missing.value.code is ErrorCode.ACCOUNT_NOT_FOUND

        # A valid selected identity cannot authorize a different route account.
        # A nonexistent numeric account cannot be assigned a fabricated UID.
        for path_id, offered in (
            (unknown_id, {**headers(account_id), LEDGER_UID_HEADER: uid}),
            (other_id, {**headers(account_id), LEDGER_UID_HEADER: uid}),
            (unknown_id, {**headers(unknown_id), LEDGER_UID_HEADER: uid}),
            (account_id, headers(account_id)),  # missing permanent UID
        ):
            response = client.request('GET', f'/api/accounts/{path_id}/taxpayer-identities',
                                      headers=offered, bind_ledger=False)
            assert response.status_code == 409, response.text
            assert response.json()['error']['code'] == 'LEDGER_IDENTITY_MISMATCH'

        # Legitimate identity selection succeeds for each actual ledger independently.
        for target in (account_id, other_id):
            actual = client.get(f'/api/accounts/{target}/taxpayer-identities', headers=headers(target))
            assert actual.status_code == 200, actual.text
            assert [item['id'] for item in actual.json()] == [row.id for row in _history(db, target)]
        assert _confirmation_snapshot(db) == before


def _prepare_confirmation_session(client, account_id):
    """Establish the real authenticated ledger before starting a zero-write snapshot."""
    response = client.get('/api/accounts', headers=headers(account_id))
    assert response.status_code == 200, response.text
    assert account_id in {row['id'] for row in response.json()}


def _confirmation_snapshot(db):
    """Compare complete physical business/audit state; only session auth records are excluded."""
    from tests.integration.test_ledger_identity import _physical_snapshot
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


class TestIdentityConfirmApi:
    def test_confirm_updates_status_type_and_writes_log(self, client, db, fresh_tables):
        account_id = get_account_id()
        pending = _add_unconfirmed(db, account_id)
        original_id, original_date, original_basis = pending.id, pending.effective_date, pending.basis
        with pytest.raises(BusinessError) as failure:
            resolve_identity_record(db, db.get(models.Account, account_id), date.today())
        assert failure.value.data['reason'] == 'unconfirmed'
        path = f'/api/accounts/{account_id}/taxpayer-identities/{original_id}/confirm'
        _prepare_confirmation_session(client, account_id)

        before = _confirmation_snapshot(db)
        missing = client.post(path, headers=headers(), json={})
        assert missing.status_code == 422, missing.text
        assert missing.json()['error']['code'] == 'VALIDATION_ERROR'
        assert _confirmation_snapshot(db) == before

        basis = '合成身份登记原件核实依据'
        response = client.post(path, headers=headers(), json={'basis': basis})
        assert response.status_code == 200, response.text
        body = response.json()
        new_id = body['record_id']
        assert new_id != original_id and body['superseded_record_id'] == original_id
        assert body['account_id'] == account_id and body['taxpayer_type'] == 'general'
        assert body['basis'] == basis and body['effective_date'] == original_date.isoformat()
        assert body['confirmation_status'] == 'confirmed'
        assert body['confirmed_at']
        assert body['account_taxpayer_type'] == 'general'

        db.expire_all()
        original = db.get(models.TaxpayerTypeHistory, original_id)
        row = db.get(models.TaxpayerTypeHistory, new_id)
        assert original.confirmation_status == 'unconfirmed' and original.confirmed_at is None
        assert original.basis == original_basis and original.effective_date == original_date
        assert original.taxpayer_type_l3 == 'general' and original.superseded_by_id == new_id
        assert row.confirmation_status == 'confirmed' and row.confirmed_at is not None
        assert row.effective_date == original_date and row.basis == basis
        assert row.taxpayer_type_l3 == 'general' and row.account_id == account_id
        assert len(_history(db, account_id)) == 3  # baseline, inferred original, actual verified version
        account = db.get(models.Account, account_id)
        assert account.taxpayer_type_l3 == 'general'
        assert resolve_identity_record(
            db, account, date.today())['record_id'] == new_id
        log = db.query(models.OperationLog).filter_by(
            account_id=account_id, entity_type='taxpayer_identity_history',
            entity_id=new_id).one()
        assert log.operation == 'update'
        assert log.detail == f'追加真实依据身份版本：{original_id} → {new_id}'
        assert log.business_source == {'original_record_id': original_id,
                                       'new_record_id': new_id, 'effective_date': original_date.isoformat()}

    def test_confirm_is_account_scoped(self, client, db, fresh_tables):
        other = client.post('/api/accounts', json={
            "type": 'company', "taxpayer_type": 'small_scale', "urban_tax_rate_tier": 'city',
            'name': '虚构其他账本', 'code': 'IDENTITY-CONFIRM-OTHER'}, headers=headers())
        assert other.status_code == 200, other.text
        other_id = other.json()['id']
        pending = _add_unconfirmed(db, get_account_id())
        original_id = pending.id
        path = f'/api/accounts/{other_id}/taxpayer-identities/{original_id}/confirm'
        facts = {'basis': '合成实际核实依据'}
        before = _confirmation_snapshot(db)
        wrong_header = client.post(path, headers=headers(), json=facts)
        assert wrong_header.status_code == 409, wrong_header.text
        assert wrong_header.json()['error']['code'] == 'LEDGER_IDENTITY_MISMATCH'
        assert _confirmation_snapshot(db) == before

        # The authorized target header now reaches the actual source lookup,
        # and still must not read/confirm the original from the other ledger.
        response = client.post(path, headers=headers(other_id), json=facts)
        assert response.status_code == 422, response.text
        error = response.json()['error']
        assert error['code'] == 'VALIDATION_ERROR' and '身份记录不存在' in error['message']
        assert '推断基线' not in response.text
        assert _confirmation_snapshot(db) == before
        db.expire_all()
        assert db.get(models.TaxpayerTypeHistory, original_id).confirmation_status == 'unconfirmed'

    def test_confirm_already_confirmed_record_is_rejected(self, client, db, fresh_tables):
        account_id = get_account_id()
        record = _history(db, account_id)[0]
        assert record.confirmation_status == 'confirmed'
        record_id = record.id
        _prepare_confirmation_session(client, account_id)
        before = _confirmation_snapshot(db)
        response = client.post(
            f'/api/accounts/{account_id}/taxpayer-identities/{record_id}/confirm',
            headers=headers(), json={'basis': '合成重新核对原件'})
        assert response.status_code == 422, response.text
        assert response.json()['error']['code'] == 'VALIDATION_ERROR'
        assert '已确认' in response.json()['error']['message']
        assert _confirmation_snapshot(db) == before

    def test_confirm_superseded_record_is_rejected(self, client, db, fresh_tables):
        account_id = get_account_id()
        changed = client.put(f'/api/accounts/{account_id}', json={
            'name': '虚构更正账本', 'taxpayer_type': 'general',
            'effective_date': '2026-06-17', 'basis': '一般纳税人登记通知书'}, headers=headers())
        assert changed.status_code == 200, changed.text
        record = _history(db, account_id)[-1]
        record_id = record.id
        corrected = client.post(
            f'/api/accounts/{account_id}/taxpayer-identities/{record_id}/correction',
            json={'effective_date': '2026-06-18', 'taxpayer_type': 'general',
                  'basis': '登记日期更正'}, headers=headers())
        assert corrected.status_code == 200, corrected.text
        before = _confirmation_snapshot(db)
        response = client.post(
            f'/api/accounts/{account_id}/taxpayer-identities/{record_id}/confirm',
            headers=headers(), json={'basis': '合成重新核对原件'})
        assert response.status_code == 422, response.text
        assert response.json()['error']['code'] == 'VALIDATION_ERROR'
        assert '已被更正' in response.json()['error']['message']
        assert _confirmation_snapshot(db) == before


class TestAssistantSwitch:
    @pytest.fixture(autouse=True)
    def _authenticated_mcp(self, client, db, fresh_tables, monkeypatch):
        from collections import defaultdict
        from instance_identity import get_runtime_identity
        from mcp_server import account_context, tools
        from routers import auth
        from test_support.auth import ensure_test_admin, login_test_mcp_host
        from test_support.ledger_binding import discovered_test_selection

        monkeypatch.delenv("INVENTORY_MCP_ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
        monkeypatch.setattr(account_context, "_current_account_id", 0)
        monkeypatch.setattr(account_context, "_current_ledger_uid", None)
        monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
        with pytest.raises(BusinessError) as anonymous:
            tools.get_connection_context({})
        assert anonymous.value.code is ErrorCode.AUTH_REQUIRED
        monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
        account_id = get_account_id()
        ensure_test_admin(db, account_id=account_id)
        self.login_headers = login_test_mcp_host(client, get_runtime_identity()["instance_id"])
        context = tools.get_connection_context({})
        assert context['current_account'] is None
        selection = discovered_test_selection(tools, {
            'account_id': account_id, 'instance_id': context['identity']['instance_id'],
        })
        assert tools.set_current_account(selection)['current_account']['ledger_uid'] == selection['ledger_uid']
        self.tools = tools
        self.db = db

    def _select_account(self):
        assert self.tools.get_connection_context({})['current_account']['id'] == get_account_id()
        return self.tools

    def test_legacy_month_argument_is_rejected(self):
        tools = self._select_account()
        before = _confirmation_snapshot(self.db)
        with pytest.raises(BusinessError) as failure:
            tools.TOOL_HANDLERS['switch_taxpayer_type'](
                {'taxpayer_type': 'general', 'effective_period': '2026-06'})
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert '生效日期' in failure.value.message
        assert failure.value.data['deprecated_field'] == 'effective_period'
        assert _confirmation_snapshot(self.db) == before

    def test_month_only_date_is_rejected_without_guessing_first_day(self):
        tools = self._select_account()
        before = _confirmation_snapshot(self.db)
        for value in ('2026-06', '2026-6'):
            with pytest.raises(BusinessError) as failure:
                tools.TOOL_HANDLERS['switch_taxpayer_type'](
                    {'taxpayer_type': 'general', 'effective_date': value})
            assert failure.value.code is ErrorCode.VALIDATION_ERROR
            assert 'YYYY-MM-DD' in failure.value.message
            assert failure.value.data['field'] == 'effective_date'
            assert _confirmation_snapshot(self.db) == before

    def test_dry_run_echoes_full_effective_date(self):
        tools = self._select_account()
        before = _confirmation_snapshot(self.db)
        result = tools.TOOL_HANDLERS['switch_taxpayer_type'](
            {'taxpayer_type': 'general', 'effective_date': '2026-06-17', 'basis': '合成身份通知', 'dry_run': True})
        assert result['ok'] is True
        assert result['dry_run'] is True
        assert result['effective_date'] == '2026-06-17'
        assert result['history_checked'] is True
        assert result['basis'] == '合成身份通知'
        assert '2026-06-17' in result['accounting_hint']
        assert _confirmation_snapshot(self.db) == before

    def test_switch_records_confirmed_change_on_given_day(self, client, db):
        from commands import confirmation

        tools = self._select_account()
        account_id = get_account_id()
        payload = {'taxpayer_type': 'general', 'effective_date': '2026-06-17', 'basis': '合成身份通知'}
        initial = [(row.id, row.taxpayer_type_l3, row.effective_date) for row in _history(db, account_id)]
        db.rollback()
        prior = confirmation._auto_confirm.set(False)
        try:
            with pytest.raises(confirmation.ConfirmationRequired) as pending:
                tools.TOOL_HANDLERS['switch_taxpayer_type'](payload)
            token = pending.value.token
            db.expire_all()
            assert [(row.id, row.taxpayer_type_l3, row.effective_date) for row in _history(db, account_id)] == initial
            db.rollback()
            approved = client.post(f'/api/confirm/{token}', headers={**headers(account_id), **self.login_headers})
            assert approved.status_code == 200, approved.text
            assert approved.json()['status'] == 'approved'
            db.expire_all()
            assert [(row.id, row.taxpayer_type_l3, row.effective_date) for row in _history(db, account_id)] == initial
            db.rollback()
            result = tools.TOOL_HANDLERS['switch_taxpayer_type']({**payload, 'confirm_token': token})
        finally:
            confirmation._auto_confirm.reset(prior)
        assert result['ok'] is True, result
        db.expire_all()
        rows = _history(db, account_id)
        assert [(row.id, row.taxpayer_type_l3, row.effective_date) for row in rows[:-1]] == initial
        assert rows[-1].taxpayer_type_l3 == 'general'
        assert rows[-1].effective_date == date(2026, 6, 17)
        assert rows[-1].confirmation_status == 'confirmed'
