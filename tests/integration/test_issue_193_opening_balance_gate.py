"""#193 期初余额写入门禁

两档独立判定，都要显式确认（force=True）才落库：
档1 遮蔽——已有未冲红期初且新期初日期不早于它，与有没有业务凭证无关；
档2 补建——没有原期初但账套已有已过账业务凭证，期初晚于业务会重复计入。
PUT/DELETE 由 readonly 中间件无条件 403，命令层另有一道拒绝门禁兜住直接 dispatch。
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

# 期初 13 项按裁定一全部必填、零余额显式写 0；force 也是必填显式位
ZERO_OPENING_FIELDS = {"cash_balance": "0", "accounts_receivable": "0", "inventory_value": "0",
    "fixed_assets_original": "0", "accumulated_depreciation": "0", "intangible_assets_original": "0",
    "accumulated_amortization": "0", "accounts_payable": "0", "tax_payable": "0",
    "long_term_borrowings": "0", "retained_earnings": "0"}
FIRST_OPENING = {"date": "2026-01-01", "bank_balance": "100000", "paid_in_capital": "100000", **ZERO_OPENING_FIELDS}
SECOND_OPENING = {"date": "2026-07-01", "bank_balance": "200000", "paid_in_capital": "200000", **ZERO_OPENING_FIELDS}
SHADOW_CODE = "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"
LATE_CODE = "OPENING_BALANCE_LATE_CONFIRM_REQUIRED"


def post_opening(client, body, force=False):
    payload = dict(body)
    payload["force"] = bool(force)
    return client.post("/api/opening-balances", json=payload, headers=headers())


def add_bank_inflow(client):
    """银行流水：过账到总账，属票面点名的漏查类别。"""
    resp = client.post("/api/cash-flows/transactions", json={
        "type": "inflow",
        "amount": 5000,
        "description": "虚构银行进账",
        "transaction_date": "2026-06-20",
        # 对方科目是分类的派生输入，必填（#251）
        "counter_account_code": "6001",
    }, headers=headers())
    assert resp.status_code == 200, resp.text


def openings(db):
    return db.query(OpeningBalance).filter(
        OpeningBalance.account_id == 1,
        OpeningBalance.is_reversed == False,
    ).all()


def error_of(resp):
    assert resp.status_code == 409, resp.text
    return resp.json()["error"]


class TestShadowTier:
    """档1：只建过期初、尚无业务凭证的账套，连建期初同样要确认。"""

    def test_01_first_opening_needs_no_force(self, client, db):
        assert post_opening(client, FIRST_OPENING).status_code == 200
        assert len(openings(db)) == 1

    def test_02_second_opening_without_force_rejected(self, client, db):
        error = error_of(post_opening(client, SECOND_OPENING))

        assert error["code"] == SHADOW_CODE
        assert error["action"] == "user_confirm"
        assert "遮蔽原期初" in error["message"]
        assert error["data"]["previous_date"] == "2026-01-01"
        assert error["data"]["previous_id"] >= 1
        assert "无" not in error["message"], "文案不得出现『遮蔽原期初 无』这种自相矛盾"
        assert len(openings(db)) == 1, "未确认的期初不得落库"

    def test_03_confirmed_opening_persists_and_is_audited(self, client, db):
        accepted = post_opening(client, SECOND_OPENING, force=True)
        assert accepted.status_code == 200, accepted.text
        assert len(openings(db)) == 2

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "create",
        ).order_by(OperationLog.id.desc()).first()
        assert "遮蔽原期初" in audit.detail
        assert "100000" in audit.detail and "200000" in audit.detail
        assert audit.operator, "审计必须记下操作人"

    def test_04_shadow_tier_wins_over_late_tier(self, client, db):
        """既有原期初又有业务凭证时报档1，且不谎称"无原期初"。"""
        add_bank_inflow(client)

        error = error_of(post_opening(client, {"date": "2027-01-01", "bank_balance": "300000",
                                               "paid_in_capital": "300000", **ZERO_OPENING_FIELDS}))
        assert error["code"] == SHADOW_CODE
        assert error["data"]["previous_date"] == "2026-07-01"


class TestShadowAuditRecordsOperator:
    """命令层带确认落库时，审计里的操作人必须是真实执行人。"""

    def test_forced_create_audits_explicit_operator(self, client, db):
        post_opening(client, FIRST_OPENING)
        post_opening(client, SECOND_OPENING, force=True)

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


class TestLateTierRejection:
    """档2：没有原期初，但账套已有过账业务凭证。"""

    def test_opening_after_business_without_force_rejected(self, client, db):
        add_bank_inflow(client)

        error = error_of(post_opening(client, FIRST_OPENING))

        assert error["code"] == LATE_CODE
        assert "重复计入" in error["message"]
        assert error["data"]["move_count"] == 1
        assert "previous_date" not in error["data"], "档2 没有原期初，不得带遮蔽字段"
        assert len(openings(db)) == 0


class TestLateTierConfirmation:
    """档2 带确认落库：审计只写重复计入影响，不写遮蔽。"""

    def test_opening_after_business_with_force_allowed(self, client, db):
        add_bank_inflow(client)

        accepted = post_opening(client, FIRST_OPENING, force=True)
        assert accepted.status_code == 200, accepted.text

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "create",
        ).order_by(OperationLog.id.desc()).first()
        assert "1 张已过账业务凭证" in audit.detail
        assert "遮蔽原期初" not in audit.detail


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
