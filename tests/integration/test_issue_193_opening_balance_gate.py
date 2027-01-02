"""#193 期初余额写入门禁

两档独立判定：
档1 旧期初替换——已有未冲红期初时，旧期初未影响后续业务也要显式确认（force=True）
后才冲红旧期初并按新数字重建；旧期初已影响后续业务时直接拒绝自动替换。
档2 补建——没有原期初但账套已有已过账业务凭证，期初晚于业务会重复计入，需显式确认。
PUT/DELETE 由 readonly 中间件无条件 403（期初只支持重开，不提供改删命令入口）。
"""
from commands.base import dispatch
from commands.finance_commands import (
    CreateOpeningBalance,
)
from datetime import date
from models import OperationLog, OpeningBalance
from tests.helpers import headers
from tests.integration.test_opening_correction_478 import reviewed_opening_payload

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
    """造一笔已过账的业务凭证（期初闸门档2 的判据是「有任何非期初凭证」）。

    手工现金新建已关闭，改用费用单：它仍走正式入口、会过账到总账，
    同样属于「票面点名的已发生业务」。
    """
    resp = client.post("/api/expenses", json={
        "category": "办公用品",
        "functional_category": "管理费用",
        "amount": "5000.00",
        "expense_date": "2026-06-20",
        "payment_method": "company",
        "description": "虚构：期初前已发生的办公支出",
    }, headers=headers())
    assert resp.status_code in (200, 201), resp.text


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
        assert "冲红旧期初" in error["message"]
        assert error["data"]["previous_date"] == "2026-01-01"
        assert error["data"]["previous_id"] >= 1
        assert "无" not in error["message"], "文案不得出现『冲红旧期初 无』这种自相矛盾"
        assert len(openings(db)) == 1, "未确认的期初不得落库"

    def test_03_confirmed_opening_persists_and_is_audited(self, client, db):
        accepted = post_opening(client, reviewed_opening_payload(client, SECOND_OPENING, headers=headers()), force=True)
        assert accepted.status_code == 200, accepted.text
        active = openings(db)
        assert len(active) == 1, "新期初只生效一次，旧期初冲红后不再有效"
        assert active[0].date_l1.isoformat() == "2026-07-01"
        old = db.query(OpeningBalance).filter(
            OpeningBalance.account_id == 1,
            OpeningBalance.date_l1 == date(2026, 1, 1),
        ).first()
        assert old is not None and old.is_reversed is True, "旧期初记录保留为历史"

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "create",
        ).order_by(OperationLog.id.desc()).first()
        assert "冲红旧期初" in audit.detail
        assert "100000" in audit.detail and "200000" in audit.detail
        assert audit.operator, "审计必须记下操作人"
        reverse_audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "reverse",
            OperationLog.entity_id == old.id,
        ).first()
        assert reverse_audit is not None, "冲红旧期初必须留下更正审计"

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
        post_opening(client, reviewed_opening_payload(client, SECOND_OPENING, headers=headers()), force=True)

        target = reviewed_opening_payload(client, {
            **ZERO_OPENING_FIELDS, "date": "2027-01-01",
            "bank_balance": "300000", "paid_in_capital": "300000",
        }, headers=headers())
        from schemas.finance import OpeningBalanceCreate
        dispatch(CreateOpeningBalance(
            account_id=1, operator="bigboss", **OpeningBalanceCreate.model_validate(target).model_dump()), db)

        audit = db.query(OperationLog).filter(
            OperationLog.account_id == 1,
            OperationLog.entity_type == "opening_balance",
            OperationLog.operation == "create",
            OperationLog.operator == "bigboss",
        ).order_by(OperationLog.id.desc()).first()
        assert audit is not None, "带确认落库必须留下审计"
        assert "冲红旧期初" in audit.detail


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
        assert "冲红旧期初" not in audit.detail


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
