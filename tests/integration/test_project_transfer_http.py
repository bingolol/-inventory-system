"""#166 C3 接口层验收：完工结转 + 幂等 + 冲红 + 勾稽走进程内 TestClient。

命令层判据在 tests/unit/test_project_transfer.py；本文件只证明 HTTP 入口契约真实存在，
并覆盖票面"接口层测试覆盖幂等/冲红/勾稽"在接口层的形态。
"""
import uuid
from decimal import Decimal

from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from enums import ProjectCostEntryType, ProjectStatus
from models import Project, ProjectCostTransfer
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _project(db):
    project = Project(account_id=1, name=f"结转项目-{uuid.uuid4().hex[:8]}",
                      status=ProjectStatus.ACTIVE)
    db.add(project)
    db.commit()
    return project


def _collect_http(client, project_id, amount):
    """HTTP 挂一条外包归集行（借 4001 / 贷 2202），让 4001 有对应借方余额。"""
    resp = client.post('/api/projects/cost-entries', json={
        "project_id": project_id,
        "entry_type": ProjectCostEntryType.OUTSOURCE_SERVICES,
        "amount": str(amount),
        "entry_date": "2026-06-10",
        "channel": "payable",
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()["entity_id"]


def _voucher_rows(db, source_id, is_reversal=False):
    move = db.query(AccountMove).filter_by(
        source_model=EntityType.PROJECT_TRANSFER.value,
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
            source_model=EntityType.PROJECT_TRANSFER.value,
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
