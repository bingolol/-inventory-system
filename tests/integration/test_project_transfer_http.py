"""#166 C3 接口层验收：完工结转 + 幂等 + 冲红 + 勾稽走进程内 TestClient。

命令层判据在 tests/unit/test_project_transfer.py；本文件只证明 HTTP 入口契约真实存在，
并覆盖票面"接口层测试覆盖幂等/冲红/勾稽"在接口层的形态。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST, SELLING_EXPENSES
from enums import ProjectCostEntryType, ProjectStatus
from models import Project, ProjectCostEntry, ProjectCostTransfer
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import ensure_default_account
from tests.unit.test_engine_period_close import post_manual_move

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _seed_pnl_and_close_june(db, client):
    """走真实月结链路关 2026-06。空期间 close_period 不落 period_close 凭证，
    is_period_closed 两判据都会落空；先布置 1 元销售费用让损益结转真过账。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    post_manual_move(db, ledger.id,
                     [(SELLING_EXPENSES, Decimal("1.00"), Decimal("0"))],
                     datetime(2026, 6, 20))
    resp = client.post('/api/finance/month-close',
                       json={'period': '2026-06', 'require_confirm': False},
                       headers=HEADERS)
    assert resp.status_code == 200, resp.text


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(db):
    project = Project(account_id=1, name=f"结转项目-{uuid.uuid4().hex[:8]}",
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.commit()
    return project


def _collect_http(client, project_id, amount, entry_date="2026-06-10"):
    """HTTP 挂一条外包归集行（借 4001 / 贷 2202），让 4001 有对应借方余额。"""
    resp = client.post('/api/projects/cost-entries', json={
        "withholding_tax_amount": 0,
        "project_id": project_id,
        "entry_type": ProjectCostEntryType.OUTSOURCE_SERVICES,
        "amount": str(amount),
        "entry_date": entry_date,
        "channel": "payable",
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()["entity_id"]


def _voucher_rows(db, source_id, is_reversal=False):
    move = db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_TRANSFER.value,
        source_id=source_id, is_reversal=is_reversal).one()
    rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id == move.id)
        .all()
    )
    debits = {c: d for c, d, _ in rows if d}
    credits = {c: cr for c, _, cr in rows if cr}
    return move, debits, credits


class TestProjectTransferHttp:
    def test_transfer_idempotent_reversal_over_http(self, db, client):
        project = _project(db)
        _collect_http(client, project.id, "1500.00")

        first = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-30",
        }, headers=HEADERS)
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["success"] is True
        assert body["entity_type"] == EntityType.PROJECT_TRANSFER.value
        batch_id = body["entity_id"]
        assert body["data"]["amount"] == 1500.0
        assert body["data"]["status"] == "posted"

        db.expire_all()
        _move, debits, credits = _voucher_rows(db, batch_id)
        assert debits == {MAIN_BUSINESS_COST: Decimal("1500.00")}
        assert credits == {PRODUCTION_COST: Decimal("1500.00")}

        # 整项目重复结转幂等：返回原批次，凭证数不再增加
        second = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-30",
        }, headers=HEADERS)
        assert second.status_code == 200, second.text
        assert second.json()["entity_id"] == batch_id
        assert second.json()["data"]["idempotent_replay"] is True
        db.expire_all()
        assert db.query(AccountMove).filter_by(
            source_type=EntityType.PROJECT_TRANSFER.value,
            source_id=batch_id, is_reversal=False).count() == 1
        assert db.query(ProjectCostTransfer).filter_by(id=batch_id).count() == 1

        # 红冲对称：批次转 reversed，新增一张红冲凭证，不删原凭证/明细
        moves_before = db.query(AccountMove).count()
        reverse = client.post('/api/projects/transfers/reverse', json={
            "transfer_id": batch_id,
        }, headers=HEADERS)
        assert reverse.status_code == 200, reverse.text
        assert reverse.json()["data"]["status"] == "reversed"
        db.expire_all()
        assert db.query(ProjectCostTransfer).filter_by(id=batch_id).one().status == "reversed"
        assert db.query(AccountMove).count() > moves_before
        _rv, rev_debits, rev_credits = _voucher_rows(db, batch_id, is_reversal=True)
        assert rev_debits == {PRODUCTION_COST: Decimal("1500.00")}
        assert rev_credits == {MAIN_BUSINESS_COST: Decimal("1500.00")}

    def test_transfer_ledger_mismatch_is_rejected_over_http(self, db, client):
        project = _project(db)
        _collect_http(client, project.id, "1500.00")

        bad = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-30",
            "expected_amount": "6000.00",  # 台账合计是 1500.00
        }, headers=HEADERS)
        assert bad.status_code == 422, bad.text
        error = _error(bad)
        assert error["code"] == "PROJECT_TRANSFER_LEDGER_MISMATCH"

        db.expire_all()
        assert db.query(ProjectCostTransfer).filter_by(
            project_id=project.id).count() == 0


class TestProjectTransferPeriodClosedHttp:
    """M4 月结门禁：真实月结关掉 2026-06 后，结转带 6 月凭证日、红冲带 6 月红冲日
    一律 PERIOD_CLOSED，不落批次、不落凭证；未结期间（7 月）不受影响。"""

    @pytest.fixture(scope="class", autouse=True)
    def _close_june(self, client, _fresh_module_schema):
        """先经真实 HTTP 结转一笔 6 月成本，再正式月结；保留合法原件供显式红冲反控。"""
        session = _fresh_module_schema()
        try:
            ensure_default_account(session, account_id=1)
            created = client.post('/api/projects', json={
                "name": f"关期红冲-{uuid.uuid4().hex[:8]}", "status": ProjectStatus.ACTIVE,
            }, headers=HEADERS)
            assert created.status_code == 200, created.text
            project_id = created.json()["data"]["id"]
            _collect_http(client, project_id, "1500.00")
            transfer = client.post('/api/projects/transfers', json={
                "project_id": project_id, "transfer_date": "2026-06-25",
            }, headers=HEADERS)
            assert transfer.status_code == 200, transfer.text
            batch_id = transfer.json()["entity_id"]
            # 留另一笔有真实原券的未结转成本，验证已关期时的转移门禁。
            pending = client.post('/api/projects', json={
                "name": f"待结转-{uuid.uuid4().hex[:8]}", "status": ProjectStatus.ACTIVE,
            }, headers=HEADERS)
            assert pending.status_code == 200, pending.text
            pending_project_id = pending.json()["data"]["id"]
            _collect_http(client, pending_project_id, "1500.00", entry_date="2026-06-10")
            _seed_pnl_and_close_june(session, client)
            return {"batch_id": batch_id, "unclosed_project_id": pending_project_id}
        finally:
            session.close()

    def test_transfer_rejected_when_period_closed(self, db, client, _close_june):
        project_id = _close_june["unclosed_project_id"]
        entry = db.query(ProjectCostEntry).filter_by(account_id=1, project_id=project_id).one()
        assert entry.voucher_ref is not None
        assert db.query(AccountMove).filter_by(id=entry.voucher_ref).one().state == "posted"
        batches_before = db.query(ProjectCostTransfer).count()
        moves_before = db.query(AccountMove).count()

        response = client.post('/api/projects/transfers', json={
            "project_id": project_id, "transfer_date": "2026-06-30",
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-06"
        assert "已月结" in error["message"]
        db.expire_all()
        assert db.query(ProjectCostTransfer).count() == batches_before
        assert db.query(AccountMove).count() == moves_before

    def test_reverse_rejected_when_reversal_date_in_closed_period(self, db, client, _close_june):
        """合法显式红冲日期落在已结期间即拒；原批次与凭证不变。"""
        batch_id = _close_june["batch_id"]
        original = db.query(ProjectCostTransfer).filter_by(id=batch_id).one()
        assert original.status == "posted"
        assert original.transfer_date.isoformat() == "2026-06-25"
        moves_before = db.query(AccountMove).count()
        reversals_before = db.query(AccountMove).filter_by(is_reversal=True).count()

        response = client.post('/api/projects/transfers/reverse', json={
            "transfer_id": batch_id, "reversal_date": "2026-06-30",
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-06"
        db.expire_all()
        assert db.query(ProjectCostTransfer).filter_by(id=batch_id).one().status == "posted"
        assert db.query(AccountMove).count() == moves_before
        assert db.query(AccountMove).filter_by(is_reversal=True).count() == reversals_before

    def test_reverse_before_original_date_rejected_with_no_writes(self, db, client):
        """保留原 7/15 → 6/30 输入：不能借关期而接受早于原件的红冲。"""
        project = _project(db)
        _collect_http(client, project.id, "1500.00", entry_date="2026-07-01")
        transfer = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-07-15",
        }, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text
        july_batch_id = transfer.json()["entity_id"]
        db.expire_all()
        moves_before = db.query(AccountMove).count()
        reversals_before = db.query(AccountMove).filter_by(is_reversal=True).count()
        invalid_date = client.post('/api/projects/transfers/reverse', json={
            "transfer_id": july_batch_id, "reversal_date": "2026-06-30",
        }, headers=HEADERS)
        assert invalid_date.status_code == 422, invalid_date.text
        error = _error(invalid_date)
        assert error["code"] == "VALIDATION_ERROR"
        assert "红冲日期不得早于原结转实际日期" in error["message"]
        db.expire_all()
        assert db.query(ProjectCostTransfer).filter_by(id=july_batch_id).one().status == "posted"
        assert db.query(AccountMove).count() == moves_before
        assert db.query(AccountMove).filter_by(is_reversal=True).count() == reversals_before

    def test_transfer_open_period_still_writes(self, db, client):
        """对照：同一账本未结期间（7 月）结转正常过账，门禁只挡已结月份。"""
        project = _project(db)
        _collect_http(client, project.id, "1500.00", entry_date="2026-07-01")

        response = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-07-15",
        }, headers=HEADERS)

        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "posted"


class TestProjectReverseAfterPeriodClosedHttp:
    """真实红冲场景：6 月先结转、月结后再红冲（reversal_date 缺省沿用原结转日期）——
    红冲凭证会落回已结的 6 月，必须 PERIOD_CLOSED 拒绝，而不是写出一张 6 月红冲凭证。"""

    def test_reverse_after_close_rejected_with_default_date(self, db, client):
        project = _project(db)
        _collect_http(client, project.id, "1500.00")

        transfer = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-25",
        }, headers=HEADERS)
        assert transfer.status_code == 200, transfer.text
        batch_id = transfer.json()["entity_id"]

        _seed_pnl_and_close_june(db, client)
        moves_before = db.query(AccountMove).count()

        response = client.post('/api/projects/transfers/reverse', json={
            "transfer_id": batch_id,
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-06"
        db.expire_all()
        assert db.query(ProjectCostTransfer).filter_by(id=batch_id).one().status == "posted"
        assert db.query(AccountMove).count() == moves_before


class TestProjectTransferReplayAfterPeriodClosedHttp:
    """M4 门禁与幂等重放的顺序：整项目重发命中首次批次只读返回、不写库，
    因此重放判定放在门禁之前——月结后重发同一结转仍能拿到原批次。"""

    def test_transfer_replay_after_close_returns_first_batch(self, db, client):
        project = _project(db)
        _collect_http(client, project.id, "1500.00")

        first = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-25",
        }, headers=HEADERS)
        assert first.status_code == 200, first.text
        batch_id = first.json()["entity_id"]

        _seed_pnl_and_close_june(db, client)

        batches_before = db.query(ProjectCostTransfer).count()
        moves_before = db.query(AccountMove).count()

        replay = client.post('/api/projects/transfers', json={
            "project_id": project.id, "transfer_date": "2026-06-25",
        }, headers=HEADERS)

        assert replay.status_code == 200, replay.text
        assert replay.json()["entity_id"] == batch_id
        assert replay.json()["data"]["idempotent_replay"] is True
        db.expire_all()
        assert db.query(ProjectCostTransfer).count() == batches_before
        assert db.query(AccountMove).count() == moves_before
