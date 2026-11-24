"""#293 用工性质待核：HTTP 层验收。

真实事项形状：200 元临时工已过个人垫付（借4001/贷2241），确认与项目有关但用工关系
记不清。待核行只许关联已有垫付（不重复过账），确认前禁结转；专用确认端点填正式
性质+依据后放行，事实旧值→新值留审计。
"""
import uuid
from decimal import Decimal

import models
from account_codes import (
    BANK_DEPOSITS, MAIN_BUSINESS_COST, OTHER_PAYABLES, PRODUCTION_COST,
)
from models_facts import BusinessFactRecord
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from utils import _d

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}

PENDING = "用工性质待核"
EVIDENCE = "bigboss 口述：与联通项目有关，临时工按次结算；用工关系待进一步确认"


def _exact(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(client) -> int:
    response = client.post('/api/projects', json={
        'name': f'联通项目-{uuid.uuid4().hex[:6]}', 'status': 'active'}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def _advance(client, amount='200.00') -> dict:
    response = client.post('/api/personal-advances', json={
        'advancer_name': '陈洪亮',
        'amount': amount,
        'advance_date': '2026-11-07',
        'debit_account_code': PRODUCTION_COST,
        'description': '临时工费用（用工性质待核）',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    return {'id': body['entity_id'], 'advance_no': body['data']['advance_no']}


def _link(client, project_id, advance_id, engagement=PENDING, **overrides):
    payload = {
        'project_id': project_id,
        'entry_type': 'labor',
        'personal_advance_id': advance_id,
        'entry_date': '2026-11-07',
        'withholding_tax_amount': '0.00',
        'labor_engagement': engagement,
        'labor_evidence_source': 'user_statement',
        'labor_evidence_detail': EVIDENCE,
        'notes': '200 元临时工，用工性质待核',
    }
    payload.update(overrides)
    return client.post('/api/projects/cost-entries', json=payload, headers=HEADERS)


def _confirm(client, entry_id, engagement='一次性劳务', **overrides):
    payload = {
        'labor_engagement': engagement,
        'labor_evidence_source': 'user_statement',
        'labor_evidence_detail': '已核实：临时招用按次结算，无考勤管理关系，属一次性劳务',
    }
    payload.update(overrides)
    return client.post(f'/api/projects/cost-entries/{entry_id}/confirm-labor',
                       json=payload, headers=HEADERS)


def _fact(db, entry_id):
    return db.query(BusinessFactRecord).filter_by(
        subject_type=EntityType.PROJECT_COST_ENTRY.value,
        subject_id=entry_id, fact_kind='labor_engagement').one()


def _balance(db, account_id, code) -> Decimal:
    ledger = db.query(Ledger).join(
        models.Account, Ledger.code == models.Account.code
    ).filter(models.Account.id == account_id).one()
    rows = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(LedgerAccount.ledger_id == ledger.id,
                LedgerAccount.code.like(f"{code}%"))
        .all()
    )
    return sum((_d(debit) - _d(credit) for debit, credit in rows), Decimal("0")).quantize(
        Decimal("0.01"))


class TestPendingLaborLink:
    """待核只许关联已有垫付：沿用凭证不重复过账，事实记为未确认的待核。"""

    def test_pending_link_reuses_advance_and_records_unconfirmed_fact(self, db, client):
        project_id = _project(client)
        advance = _advance(client)

        db.expire_all()
        payable_before = _balance(db, 1, OTHER_PAYABLES)
        bank_before = _balance(db, 1, BANK_DEPOSITS)
        moves_before = db.query(AccountMove).count()

        response = _link(client, project_id, advance['id'])
        assert response.status_code == 200, response.text
        body = response.json()
        assert _exact(body['data']['amount']) == Decimal('200.00')
        assert body['data']['labor_engagement'] == PENDING
        assert body['data']['personal_advance_no'] == advance['advance_no']

        db.expire_all()
        assert db.query(AccountMove).count() == moves_before
        assert _balance(db, 1, OTHER_PAYABLES) == payable_before
        assert _balance(db, 1, BANK_DEPOSITS) == bank_before
        fact = _fact(db, body['entity_id'])
        assert fact.value == PENDING
        assert not fact.confirmed

    def test_pending_with_new_payment_channel_rejected(self, db, client):
        project_id = _project(client)
        db.expire_all()
        entries_before = db.query(models.ProjectCostEntry).count()

        response = _link(client, project_id, None, personal_advance_id=None,
                         amount='200.00', channel='payable')
        assert response.status_code == 422, response.text
        assert _error(response)['code'] == 'PROJECT_LABOR_PENDING_REQUIRES_ADVANCE'
        db.expire_all()
        assert db.query(models.ProjectCostEntry).count() == entries_before

    def test_pending_with_withholding_rejected(self, db, client):
        project_id = _project(client)
        advance = _advance(client)
        response = _link(client, project_id, advance['id'], withholding_tax_amount='40.00')
        assert response.status_code == 422, response.text
        assert _error(response)['code'] == 'PROJECT_LABOR_WITHHOLDING_INVALID'


class TestPendingLaborTransferGate:
    """待核行禁结转：按批次勾选与整项目结转都拒绝并点名，确认后放行。"""

    def test_transfer_blocked_in_both_modes(self, db, client):
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']

        db.expire_all()
        batches_before = db.query(models.ProjectCostTransfer).count()
        moves_before = db.query(AccountMove).count()

        by_ids = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-11-07',
            'entry_ids': [entry_id],
        }, headers=HEADERS)
        assert by_ids.status_code == 422, by_ids.text
        error = _error(by_ids)
        assert error['code'] == 'PROJECT_LABOR_ENGAGEMENT_PENDING'
        assert f'#{entry_id}' in error['message']

        whole = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-11-07',
        }, headers=HEADERS)
        assert whole.status_code == 422, whole.text
        assert _error(whole)['code'] == 'PROJECT_LABOR_ENGAGEMENT_PENDING'

        db.expire_all()
        assert db.query(models.ProjectCostTransfer).count() == batches_before
        assert db.query(AccountMove).count() == moves_before

    def test_formal_engagement_transfers_without_confirm(self, db, client):
        """两个正式值行为不变：关联垫付的一次性劳务行无需确认即可结转。"""
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id'],
                         engagement='一次性劳务').json()['entity_id']
        transfer = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-11-07',
            'entry_ids': [entry_id],
        }, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text
        body = transfer.json()
        transfer_id = body['entity_id']
        assert body['data']['transfer_id'] == transfer_id
        assert body['data']['project_id'] == project_id
        assert _exact(body['data']['amount']) == Decimal('200.00')
        assert body['data']['entry_count'] == 1
        assert body['data']['status'] == 'posted'
        assert body['data']['voucher_ref'] is not None

        db.expire_all()
        batch = db.query(models.ProjectCostTransfer).filter_by(id=transfer_id).one()
        assert _exact(batch.amount_l1) == Decimal('200.00')
        assert batch.entry_count == 1
        items = db.query(models.ProjectCostTransferItem).filter_by(transfer_id=transfer_id).all()
        assert len(items) == 1
        assert items[0].project_cost_entry_id == entry_id
        assert _exact(items[0].amount_l1) == Decimal('200.00')

        move = db.query(AccountMove).filter_by(
            source_type=EntityType.PROJECT_TRANSFER.value,
            source_id=transfer_id,
            is_reversal=False,
        ).one()
        lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
        assert sum((_d(line.debit_l2) for line in lines), Decimal('0')) == Decimal('200.00')
        assert sum((_d(line.credit_l2) for line in lines), Decimal('0')) == Decimal('200.00')
        amounts_by_code = {}
        for line in lines:
            code = db.query(LedgerAccount.code).filter_by(id=line.ledger_account_id).one()[0]
            amounts_by_code[code] = (_d(line.debit_l2), _d(line.credit_l2))
        assert amounts_by_code == {
            MAIN_BUSINESS_COST: (Decimal('200.00'), Decimal('0')),
            PRODUCTION_COST: (Decimal('0'), Decimal('200.00')),
        }


class TestLaborConfirm:
    """专用确认端点：正式性质+依据必填，事实旧值→新值留审计，确认后解锁结转。"""

    def test_confirm_updates_fact_audits_and_unlocks_transfer(self, db, client):
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']

        response = _confirm(client, entry_id)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['data']['previous_value'] == PENDING
        assert body['data']['labor_engagement'] == '一次性劳务'

        db.expire_all()
        fact = _fact(db, entry_id)
        assert fact.value == '一次性劳务'
        assert fact.confirmed
        audit = db.query(models.OperationLog).filter_by(
            entity_type=EntityType.PROJECT_COST_ENTRY.value,
            entity_id=entry_id, operation='update').all()
        assert any(PENDING in row.detail and '一次性劳务' in row.detail
                   for row in audit)

        db.expire_all()
        cost_before = _balance(db, 1, PRODUCTION_COST)
        main_before = _balance(db, 1, MAIN_BUSINESS_COST)
        transfer = client.post('/api/projects/transfers', json={
            'project_id': project_id, 'transfer_date': '2026-11-07',
            'entry_ids': [entry_id],
        }, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text
        db.expire_all()
        assert _balance(db, 1, PRODUCTION_COST) == cost_before - Decimal('200.00')
        assert _balance(db, 1, MAIN_BUSINESS_COST) == main_before + Decimal('200.00')

    def test_confirm_replay_is_idempotent(self, db, client):
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']
        assert _confirm(client, entry_id).status_code == 200

        db.expire_all()
        logs_before = db.query(models.OperationLog).filter_by(
            entity_type=EntityType.PROJECT_COST_ENTRY.value,
            entity_id=entry_id, operation='update').count()
        replay = _confirm(client, entry_id)
        assert replay.status_code == 200, replay.text
        assert replay.json()['data']['idempotent_replay'] is True
        db.expire_all()
        assert db.query(models.OperationLog).filter_by(
            entity_type=EntityType.PROJECT_COST_ENTRY.value,
            entity_id=entry_id, operation='update').count() == logs_before
        assert db.query(BusinessFactRecord).filter_by(
            subject_id=entry_id, fact_kind='labor_engagement').count() == 1

    def test_confirm_rejects_invalid_targets_and_missing_evidence(self, db, client):
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']

        pending_target = _confirm(client, entry_id, engagement=PENDING)
        assert pending_target.status_code == 422, pending_target.text
        assert _error(pending_target)['code'] == 'PROJECT_LABOR_CONFIRM_INVALID'

        blank_evidence = _confirm(client, entry_id, labor_evidence_detail='   ')
        assert blank_evidence.status_code == 422, blank_evidence.text

        not_found = _confirm(client, 99999)
        assert not_found.status_code == 404, not_found.text
        assert _error(not_found)['code'] == 'PROJECT_COST_ENTRY_NOT_FOUND'

        # 已是正式性质的行：同值重放可以，改判拒绝（改判走业务事实更正入口）
        assert _confirm(client, entry_id).status_code == 200
        rejudge = _confirm(client, entry_id, engagement='长期雇佣')
        assert rejudge.status_code == 422, rejudge.text
        assert _error(rejudge)['code'] == 'PROJECT_LABOR_CONFIRM_INVALID'
        db.expire_all()
        assert _fact(db, entry_id).value == '一次性劳务'

    def test_confirm_rejects_non_labor_entry(self, db, client):
        project_id = _project(client)
        outsource = client.post('/api/projects/cost-entries', json={
            'project_id': project_id, 'entry_type': 'outsource_services',
            'amount': '1500.00', 'entry_date': '2026-11-07', 'channel': 'payable',
            'withholding_tax_amount': '0.00',
        }, headers=HEADERS)
        assert outsource.status_code == 200, outsource.text
        response = _confirm(client, outsource.json()['entity_id'])
        assert response.status_code == 422, response.text
        assert _error(response)['code'] == 'PROJECT_LABOR_CONFIRM_INVALID'