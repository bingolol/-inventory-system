"""#193 期初余额写入门禁

判据：账套存在已过账业务凭证（期初凭证自身除外）即视为「已有人按这套期初挂账」。
- POST 新建期初是唯一的更正通道，遮蔽原期初必须先显式确认（force=True）；
- PUT/DELETE 由 readonly 中间件无条件 403，命令层另有一道拒绝门禁兜住直接 dispatch。
"""
import pytest
from commands.base import dispatch
from commands.finance_commands import (
    CreateOpeningBalance, DeleteOpeningBalance, UpdateOpeningBalance,
)
from decimal import Decimal
from errors import BusinessError
from models import OperationLog, OpeningBalance
from tests.helpers import headers

FIRST_OPENING = {"date": "2026-01-01", "bank_balance": "100000", "paid_in_capital": "100000"}
SECOND_OPENING = {"date": "2026-07-01", "bank_balance": "200000", "paid_in_capital": "200000"}


def post_opening(client, body, force=False):
    payload = dict(body)
    if force:
        payload["force"] = True
    return client.post("/api/opening-balances", json=payload, headers=headers())


def add_bank_inflow(client):
    """银行流水：过账到总账，属票面点名的漏查类别。"""
    resp = client.post("/api/cash-flows/transactions", json={
        "type": "inflow",
        "amount": 5000,
        "description": "虚构银行进账",
        "transaction_date": "2026-06-20",
    }, headers=headers())
    assert resp.status_code == 200, resp.text


def openings(db):
    return db.query(OpeningBalance).filter(
        OpeningBalance.account_id == 1,
        OpeningBalance.is_reversed == False,
    ).all()


class TestShadowConfirmation:
    """已有业务凭证时，新建期初必须显式确认才落库（场景链，类内共享库）。"""

    def test_01_first_opening_created(self, client):
        assert post_opening(client, FIRST_OPENING).status_code == 200

    def test_02_bank_inflow_posts_business_move(self, client, db):
        add_bank_inflow(client)
        from services.opening_balance_lock import posted_business_move_count
        assert posted_business_move_count(db, 1) == 1

    def test_03_unconfirmed_opening_rejected_and_not_persisted(self, client, db):
        rejected = post_opening(client, SECOND_OPENING)
        assert rejected.status_code == 409, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"
        assert "遮蔽" in error["message"]
        assert error["action"] == "user_confirm"
        assert error["data"]["move_count"] == 1
        assert error["data"]["previous_date"] == "2026-01-01"
        assert len(openings(db)) == 1, "未确认的期初不得落库"

    def test_04_confirmed_opening_takes_effect(self, client, db):
        accepted = post_opening(client, SECOND_OPENING, force=True)
        assert accepted.status_code == 200, accepted.text
        assert len(openings(db)) == 2

    def test_05_confirmed_create_writes_shadow_audit(self, client, db):
        dispatch(CreateOpeningBalance(
            account_id=1, operator="bigboss", date="2027-01-01",
            bank_balance=Decimal("300000"), paid_in_capital=Decimal("300000"),
            force=True), db)

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "create",
            OperationLog.operator == "bigboss",
        ).order_by(OperationLog.id.desc()).first()
        assert audit is not None, "带确认落库必须留下审计"
        assert "遮蔽原期初" in audit.detail
        assert "200000" in audit.detail and "300000" in audit.detail
        assert "已过账业务凭证" in audit.detail


class TestCleanLedgerNotBlocked:
    """建账套流程不能被误伤：无业务凭证时新建期初不需要确认。"""

    def test_openings_without_business_need_no_force(self, client, db):
        assert post_opening(client, FIRST_OPENING).status_code == 200
        assert post_opening(client, SECOND_OPENING).status_code == 200
        assert len(openings(db)) == 2


class TestCommandLayerGate:
    """命令层门禁：已有业务凭证时直接 dispatch 也要被拒。"""

    def test_update_command_rejected_after_business_posted(self, client, db):
        ob_id = post_opening(client, FIRST_OPENING).json()["data"]["id"]
        add_bank_inflow(client)

        with pytest.raises(BusinessError) as exc_info:
            dispatch(UpdateOpeningBalance(
                account_id=1, operator="test", opening_balance_id=ob_id,
                bank_balance="300000", paid_in_capital="300000"), db)
        assert exc_info.value.code == "OPENING_BALANCE_HAS_POSTED_MOVES"
        assert "修改" in exc_info.value.message

    def test_delete_command_rejected_after_business_posted(self, client, db):
        ob_id = openings(db)[0].id

        with pytest.raises(BusinessError) as exc_info:
            dispatch(DeleteOpeningBalance(
                account_id=1, operator="test", opening_balance_id=ob_id), db)
        assert exc_info.value.code == "OPENING_BALANCE_HAS_POSTED_MOVES"
        assert "删除" in exc_info.value.message


class TestCommandLayerAllowsCleanLedger:
    """无业务凭证时命令层照常可改期初。"""

    def test_update_command_allowed_on_clean_ledger(self, client, db):
        ob_id = post_opening(client, FIRST_OPENING).json()["data"]["id"]

        updated = dispatch(UpdateOpeningBalance(
            account_id=1, operator="test", opening_balance_id=ob_id,
            bank_balance="200000", paid_in_capital="200000"), db)
        assert Decimal(str(updated.bank_balance_l1)) == Decimal("200000")


class TestHttpPutDeleteStillBlocked:
    """钉住外层门：PUT/DELETE 期初仍被 readonly 中间件无条件 403。"""

    def test_put_and_delete_return_403(self, client):
        ob_id = post_opening(client, FIRST_OPENING).json()["data"]["id"]

        put = client.put(f"/api/opening-balances/{ob_id}",
                         json={"bank_balance": "200000"}, headers=headers())
        assert put.status_code == 403, put.text
        assert put.json()["error"]["code"] == "READONLY_DATA"

        delete = client.delete(f"/api/opening-balances/{ob_id}", headers=headers())
        assert delete.status_code == 403, delete.text
        assert delete.json()["error"]["code"] == "READONLY_DATA"
