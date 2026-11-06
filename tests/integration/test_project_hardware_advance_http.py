"""#290 无票硬件入口与候选清单：HTTP 层验收。

票面四件事走真实接口跑一遍：个人垫付仍一笔、银行余额不变、项目成本 +5,387、
结转后 4001 减 / 6401 增 5,387；并核对重复提交与重复结转被拦、台账与提示保留待核说明。
"""
import uuid
from decimal import Decimal

import models
from account_codes import (
    BANK_DEPOSITS, MAIN_BUSINESS_COST, OTHER_PAYABLES, PRODUCTION_COST,
)
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from utils import _d

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}

HARDWARE_NOTES = (
    "联通项目硬件，暂称「交换机一批」（金额汇总口径，不代表已核实台数）；"
    "2026-06-30 为暂估记账日；明细、型号、供应商及票据待核，未取得发票"
)


def _exact(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(client, name=None) -> int:
    response = client.post('/api/projects', json={
        'name': name or f'硬件项目-{uuid.uuid4().hex[:6]}', 'status': 'active'}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def _advance(client, amount='5387.00') -> dict:
    response = client.post('/api/personal-advances', json={
        'advancer_name': '陈洪亮',
        'amount': amount,
        'advance_date': '2026-06-30',
        'debit_account_code': PRODUCTION_COST,
        'description': '联通项目硬件，暂称交换机一批',
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    return {'id': body['entity_id'], 'advance_no': body['data']['advance_no']}


def _link(client, project_id, advance_id, **overrides):
    payload = {
        'project_id': project_id,
        'entry_type': 'hardware_no_invoice',
        'personal_advance_id': advance_id,
        'entry_date': '2026-06-30',
        'withholding_tax_amount': '0.00',
        'notes': HARDWARE_NOTES,
    }
    payload.update(overrides)
    return client.post('/api/projects/cost-entries', json=payload, headers=HEADERS)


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


class TestHardwareAdvanceLink:

    def test_link_keeps_one_advance_and_no_bank_change(self, db, client):
        """① 垫付仍一笔 ② 银行不变 ③ 项目成本 +5,387。"""
        project_id = _project(client)
        advance = _advance(client)

        db.expire_all()
        payable_before = _balance(db, 1, OTHER_PAYABLES)
        bank_before = _balance(db, 1, BANK_DEPOSITS)
        advances_before = db.query(models.PersonalAdvance).count()
        moves_before = db.query(AccountMove).count()

        response = _link(client, project_id, advance['id'])
        assert response.status_code == 200, response.text
        body = response.json()
        assert _exact(body['data']['amount']) == Decimal('5387.00')
        assert body['data']['personal_advance_no'] == advance['advance_no']
        assert body['data']['pending_details'] is True
        assert body['data']['voucher_ref'] > 0

        db.expire_all()
        assert db.query(models.PersonalAdvance).count() == advances_before
        assert _balance(db, 1, OTHER_PAYABLES) == payable_before
        assert _balance(db, 1, BANK_DEPOSITS) == bank_before
        assert db.query(AccountMove).count() == moves_before

        ledger = client.get(f'/api/projects/{project_id}/cost-entries', headers=HEADERS).json()
        assert _exact(ledger['totals']['collected_total']) == Decimal('5387.00')
        assert _exact(ledger['totals']['unclosed_amount']) == Decimal('5387.00')
        row = ledger['items'][0]
        assert row['entry_type'] == 'hardware_no_invoice'
        assert row['advance_no'] == advance['advance_no']
        assert row['pending_details'] is True
        assert row['pending_details_label'] == '明细及票据待核'
        assert '暂称' in row['notes'] and '待核' in row['notes']
        # 凭证是沿用垫付单那张，不是本行新建
        assert row['voucher_label'].startswith('沿用个人垫付单凭证')

    def test_single_entry_transfer_moves_4001_to_6401(self, db, client):
        """④ 结转后生产成本减少、营业成本增加各 5,387.00。"""
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']

        # 同项目再挂一笔普通外包成本：单笔结转不能把它一起结走
        other = client.post('/api/projects/cost-entries', json={
            'project_id': project_id, 'entry_type': 'outsource_services',
            'amount': '1500.00', 'entry_date': '2026-06-28', 'channel': 'payable',
            'withholding_tax_amount': '0.00', 'notes': '安装费',
        }, headers=HEADERS)
        assert other.status_code == 200, other.text

        db.expire_all()
        cost_before = _balance(db, 1, PRODUCTION_COST)
        main_before = _balance(db, 1, MAIN_BUSINESS_COST)
        bank_before = _balance(db, 1, BANK_DEPOSITS)

        transfer = client.post('/api/projects/transfers', json={
            'project_id': project_id,
            'transfer_date': '2026-06-30',
            'entry_ids': [entry_id],
            'expected_amount': '5387.00',
            'notes': '联通项目硬件结转',
        }, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text

        db.expire_all()
        assert _balance(db, 1, PRODUCTION_COST) == cost_before - Decimal('5387.00')
        assert _balance(db, 1, MAIN_BUSINESS_COST) == main_before + Decimal('5387.00')
        assert _balance(db, 1, BANK_DEPOSITS) == bank_before

        ledger = client.get(f'/api/projects/{project_id}/transfers', headers=HEADERS).json()
        assert len(ledger['items']) == 1
        batch = ledger['items'][0]
        assert _exact(batch['amount']) == Decimal('5387.00')
        assert batch['entry_count'] == 1
        assert batch['notes'].startswith('联通项目硬件结转')
        assert '不代表已核实设备台数' in batch['notes']
        # 另一笔外包仍在未结转里
        assert _exact(ledger['balance']['unclosed_amount']) == Decimal('1500.00')

    def test_duplicate_link_is_refused_over_http(self, db, client):
        """重复提交同一垫付单：409 + 明确错误码，不新增归集行。"""
        project_id = _project(client)
        advance = _advance(client)

        db.expire_all()
        entries_before = db.query(models.ProjectCostEntry).count()
        assert _link(client, project_id, advance['id']).status_code == 200

        again = _link(client, project_id, advance['id'])
        assert again.status_code == 409, again.text
        assert _error(again)['code'] == 'PROJECT_COST_SOURCE_COLLECTED'

        db.expire_all()
        assert db.query(models.ProjectCostEntry).count() == entries_before + 1

    def test_duplicate_transfer_over_http_is_idempotent(self, db, client):
        """重复结转同一行：沿用原批次，不生成第二张结转凭证。"""
        project_id = _project(client)
        advance = _advance(client)
        entry_id = _link(client, project_id, advance['id']).json()['entity_id']

        db.expire_all()
        transfers_before = db.query(models.ProjectCostTransfer).count()

        payload = {'project_id': project_id, 'transfer_date': '2026-06-30',
                   'entry_ids': [entry_id]}
        first = client.post('/api/projects/transfers', json=payload, headers=HEADERS)
        assert first.status_code == 200, first.text
        second = client.post('/api/projects/transfers', json=payload, headers=HEADERS)
        assert second.status_code == 200, second.text
        assert second.json()['data']['transfer_id'] == first.json()['data']['transfer_id']
        assert second.json()['data']['idempotent_replay'] is True

        db.expire_all()
        assert db.query(models.ProjectCostTransfer).count() == transfers_before + 1
        transfer_moves = db.query(AccountMove).filter_by(
            source_type=EntityType.PROJECT_TRANSFER.value,
            source_id=first.json()['data']['transfer_id'], is_reversal=False).count()
        assert transfer_moves == 1

    def test_entry_shape_errors_are_reported_with_hardware_code(self, db, client):
        """借道其它入口/类别：拒绝并给出这条线的专用错误码。"""
        project_id = _project(client)
        advance = _advance(client)

        db.expire_all()
        entries_before = db.query(models.ProjectCostEntry).count()

        no_advance = _link(client, project_id, None, personal_advance_id=None,
                           amount='5387.00', channel='payable')
        assert no_advance.status_code == 422
        assert _error(no_advance)['code'] == 'PROJECT_HARDWARE_ENTRY_INVALID'

        with_channel = _link(client, project_id, advance['id'], channel='payable')
        assert with_channel.status_code == 422
        assert _error(with_channel)['code'] == 'PROJECT_HARDWARE_ENTRY_INVALID'

        blank_notes = _link(client, project_id, advance['id'], notes='')
        assert blank_notes.status_code == 422
        assert _error(blank_notes)['code'] == 'PROJECT_HARDWARE_NOTE_REQUIRED'

        db.expire_all()
        assert db.query(models.ProjectCostEntry).count() == entries_before


class TestCollectableAdvances:

    def test_lists_only_collectable_production_cost_advances(self, db, client):
        """候选清单只给可引用的垫付单：本账本、借方 4001、未冲红、有凭证、未被归集。"""
        project_id = _project(client)
        collectable = _advance(client, '5387.00')
        already_linked = _advance(client, '200.00')
        _link(client, project_id, already_linked['id'])

        # 借 6601 的费用类垫付不在候选里（不是生产成本，挂不上归集行）
        expense_like = client.post('/api/personal-advances', json={
            'advancer_name': '陈洪亮', 'amount': '1300.00', 'advance_date': '2026-06-30',
            'debit_account_code': '6601', 'description': '6 月房租',
        }, headers=HEADERS)
        assert expense_like.status_code == 200, expense_like.text

        body = client.get('/api/projects/collectable-advances', headers=HEADERS).json()
        rows = {row['advance_no']: row for row in body['items']}
        assert collectable['advance_no'] in rows
        assert rows[collectable['advance_no']]['collectable'] is True
        assert _exact(rows[collectable['advance_no']]['amount']) == Decimal('5387.00')
        assert rows[collectable['advance_no']]['voucher_ref'] > 0

        assert rows[already_linked['advance_no']]['collectable'] is False
        assert rows[already_linked['advance_no']]['collected_entry_id'] is not None
        assert expense_like.json()['data']['advance_no'] not in rows
        assert body['note']

    def test_reversed_advance_is_not_collectable(self, db, client):
        """冲红后的垫付单凭证不再生效，候选里不可选。"""
        advance = _advance(client, '5387.00')
        reversed_response = client.post(
            f"/api/personal-advances/{advance['id']}/reverse", headers=HEADERS)
        assert reversed_response.status_code == 200, reversed_response.text

        body = client.get('/api/projects/collectable-advances', headers=HEADERS).json()
        assert all(row['advance_no'] != advance['advance_no'] for row in body['items'])
