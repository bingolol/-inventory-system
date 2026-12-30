"""#485 月结共用核对：接口集成验收。

验收覆盖：
1. 202 元错例：资产负债表仍平衡，月结预览和执行都拦下并写明原因；
2. 预览后新增错账，正式执行重新读取当前数据并拦下；
3. 修正后可以结账；模拟提交前复核失败时整体回滚；
4. 强制重算同样执行核对；
5. 没有损益可结转时仍写入期间关闭状态，不制造零金额凭证；
6. 保留 BR-12 银行对账口径：仅缺外部调节表显示「未对账」不阻断，
   已有调节表未确认仍阻断。
"""
import pytest

import commands.month_end as month_end_mod
from test_support.journal_bypass import seed_unposted_cash_reversal
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
)
from helpers import get_account_id, make_headers
from models_bank import BankReconciliation
from models_finance import AccountMove, AccountPeriod
from services.observation_period import (
    CONDITION_DUPLICATE_ENTRY,
    CONDITION_MISSED_REVERSAL,
    CONDITION_UNEXPLAINED_DIFFERENCE,
)
from test_support.reconciliation_fixtures import (
    dup_move as _dup_move,
    setup_202_error as _setup_202_error,
)
from tests.integration.test_observation_period_484 import (
    _by_key,
    _fingerprint,
    _no_invoice_sale,
    _opening,
    _receipt,
    _summary,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _preview(client, period="2026-06"):
    resp = client.get("/api/finance/month-close/preview",
                      params={"period": period}, headers=_h())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _post_close(client, *, period="2026-06", force=None, force_review=None):
    payload = {"period": period, "require_confirm": False}
    if force is not None:
        payload["force"] = force
    if force:
        review = force_review if force_review is not None else _preview(client, period)["force_review"]
        payload.update({"reason": "合成旧期间原结转核对后明确授权重算",
                        "expected_period_id": review["account_period_id"],
                        "expected_close_move_ids": review["original_move_ids"]})
    return client.post("/api/finance/month-close", json=payload, headers=_h())


def _error(response):
    return response.json()["error"]


def _clean_sale_receipt(client):
    """干净样例：期初存货 + 赊销并收款（有收入与成本，月结会真正结转）。"""
    h = _h()
    pid, _ = api_create_product(client, h)
    customer_id, _ = api_create_customer(client, h)
    bank_id, _ = api_create_bank_account(client, h)
    _opening(client, inventory="500", capital="500", items=[(pid, 10, "50")])
    sale_id = _no_invoice_sale(
        client, pid, 1, "113.00", date_str="2026-06-10", customer_id=customer_id)
    receipt_id = _receipt(client, sale_id, bank_id, "113.00", date_str="2026-06-20")
    return {
        "pid": pid,
        "customer_id": customer_id,
        "bank_id": bank_id,
        "sale_id": sale_id,
        "receipt_id": receipt_id,
    }


def _period_rows(db, name="2026-06"):
    db.expire_all()
    return db.query(AccountPeriod).filter(AccountPeriod.name == name).all()


class Test202ErrorBlockedByPreviewAndExecution:
    def test_202错例_等式仍平衡_预览和执行都拦下并写明原因(self, client, db):
        ctx = _setup_202_error(client, db)
        rows = _by_key(_summary(client))
        equation = rows["balance_sheet_equation"]
        assert equation["valid"] is True
        assert equation["state"] == "balanced"

        preview = _preview(client)
        assert preview["can_close"] is False
        missed = [
            blocker for blocker in preview["blockers"]
            if blocker.get("condition") == CONDITION_MISSED_REVERSAL
        ]
        assert len(missed) == 1, preview["blockers"]
        message = missed[0]["message"]
        assert "已证实漏冲" in message
        assert f"收款 #{ctx['receipt_id']}" in message
        assert "原收款凭证仍生效" in message
        assert missed[0]["enforced"] is True
        assert missed[0]["code"] == "OBSERVATION_BLOCKED"
        assert "evaluate_release_conditions" in missed[0]["source"]
        assert preview["closed_state"]["closed"] is False

        # 报表页与预览共用同一份：放行条件已启用阻断，月结行暂不能结账
        reconciliation = preview["reconciliation"]
        assert reconciliation["release_conditions"]["blocking_enabled"] is True
        assert reconciliation["release_conditions"]["ready"] is False
        month_end_row = _by_key(reconciliation)["month_end"]
        assert month_end_row["state"] == "blocked"
        assert month_end_row["state_label"] == "暂不能结账"
        assert "已证实漏冲" in month_end_row["note"]
        assert f"收款 #{ctx['receipt_id']}" in month_end_row["note"]

        before = _fingerprint(db)
        response = _post_close(client)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "VALIDATION_ERROR"
        assert "已证实漏冲" in error["data"]["details"]
        assert f"收款 #{ctx['receipt_id']}" in error["data"]["details"]
        assert error["data"]["period"] == "2026-06"
        assert error["data"]["stage"] == "pre_check"
        assert any(
            blocker["condition"] == CONDITION_MISSED_REVERSAL
            for blocker in error["data"]["blockers"]
        )

        # 拒绝不留任何副作用
        assert _fingerprint(db) == before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
        assert _period_rows(db) == []
        assert _preview(client)["closed_state"]["closed"] is False


class TestReReadAndRollback:
    def test_预览后新增错账_正式执行重新读取当前数据并拦下(self, client, db):
        ctx = _clean_sale_receipt(client)
        preview = _preview(client)
        assert preview["can_close"] is True, preview["blockers"]
        assert preview["blockers"] == []

        # 预览之后新增错账：收款冲销只冲流水不冲原收款凭证（历史样本）
        seed_unposted_cash_reversal(db, get_account_id(), ctx["receipt_id"])
        db.commit()
        db.expire_all()

        before = _fingerprint(db)
        response = _post_close(client)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "VALIDATION_ERROR"
        details = error["data"]["details"]
        assert "已证实漏冲" in details
        assert f"收款 #{ctx['receipt_id']}" in details
        assert "原收款凭证仍生效" in details
        assert any(
            blocker["condition"] == CONDITION_MISSED_REVERSAL
            for blocker in error["data"]["blockers"]
        )

        assert _fingerprint(db) == before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
        assert _period_rows(db) == []

    def test_修正后可以结账(self, client, db):
        ctx = _setup_202_error(client, db)
        assert _preview(client)["can_close"] is False
        blocked = _post_close(client)
        assert blocked.status_code == 422, blocked.text

        # 走正式接口冲红原收款凭证（原凭证保留、红冲凭证冲销）
        fix = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )
        assert fix.status_code == 200, fix.text

        preview = _preview(client)
        assert preview["can_close"] is True, preview["blockers"]
        assert not any(
            blocker.get("condition") == CONDITION_MISSED_REVERSAL
            for blocker in preview["blockers"]
        )

        response = _post_close(client)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ok"
        assert result["period_close"]["status"] == "ok"
        assert result["period_close"]["voucher_posted"] is True
        assert result["closed_state"]["closed"] is True

        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close",
            AccountMove.is_reversal == False,  # noqa: E712
        ).count() == 1
        periods = _period_rows(db)
        assert len(periods) == 1 and periods[0].state == "closed"

        after = _preview(client)
        assert after["closed_state"]["closed"] is True
        assert after["can_close"] is True

    def test_模拟提交前复核失败_全部回滚(self, client, db, monkeypatch):
        ctx = _clean_sale_receipt(client)
        assert _preview(client)["can_close"] is True
        before = _fingerprint(db)
        original = month_end_mod.evaluate_month_end_release
        calls = {"count": 0}

        def flaky(db_, account_id, period, *, business=None):
            calls["count"] += 1
            if calls["count"] >= 2:
                return {
                    "release_conditions": {"ready": False, "blockers": []},
                    "blockers": [{
                        "code": "OBSERVATION_BLOCKED",
                        "message": (
                            f"已证实漏冲：销售单 #{ctx['sale_id']} "
                            "收款冲销后原收款凭证仍生效（模拟提交前复核发现差异）"
                        ),
                        "source": "services.observation_period.evaluate_release_conditions",
                        "condition": CONDITION_MISSED_REVERSAL,
                        "condition_label": "已证实漏冲",
                        "item_keys": ["simulated"],
                        "items": [],
                        "enforced": True,
                    }],
                    "business": business,
                }
            return original(db_, account_id, period, business=business)

        monkeypatch.setattr(month_end_mod, "evaluate_month_end_release", flaky)

        response = _post_close(client)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["stage"] == "pre_commit"
        assert "提交前复核失败" in error["data"]["details"]
        assert "已证实漏冲" in error["data"]["details"]
        assert calls["count"] == 2

        # 计提、结转、期间关闭状态与操作日志全部回滚
        assert _fingerprint(db) == before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
        assert _period_rows(db) == []
        assert _preview(client)["closed_state"]["closed"] is False


class TestForceRecomputeSharedCheck:
    def test_强制重算同样执行核对_发现错账拦下且不改旧凭证(self, client, db):
        ctx = _clean_sale_receipt(client)
        first = _post_close(client)
        assert first.status_code == 200, first.text
        db.expire_all()
        close_moves_before = db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").all()
        assert len(close_moves_before) == 1
        old_move_id = close_moves_before[0].id

        # 已月结期间出现错账（直接复制销售凭证模拟重复入账）
        sale_move = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == ctx["sale_id"],
            AccountMove.is_reversal == False,  # noqa: E712
        ).order_by(AccountMove.id).first()
        assert sale_move is not None
        _dup_move(db, sale_move)
        db.commit()
        before = _fingerprint(db)

        response = _post_close(client, force=True)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "VALIDATION_ERROR"
        details = error["data"]["details"]
        assert "已证实" in details or "重复入账" in details or "无法解释" in details
        conditions = {
            blocker["condition"] for blocker in error["data"]["blockers"]
        }
        assert conditions & {
            CONDITION_DUPLICATE_ENTRY, CONDITION_UNEXPLAINED_DIFFERENCE,
        }
        assert error["data"]["stage"] == "pre_check"

        # 旧结转凭证未被冲红、未新增红冲或结转凭证、期间仍关闭
        assert _fingerprint(db) == before
        db.expire_all()
        old_move = db.query(AccountMove).filter(AccountMove.id == old_move_id).one()
        assert old_move.is_reversal is False
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close",
            AccountMove.is_reversal == True,  # noqa: E712
        ).count() == 0
        periods = _period_rows(db)
        assert len(periods) == 1 and periods[0].state == "closed"

    def test_强制重算干净期间可重做且提交前复核通过(self, client, db):
        _clean_sale_receipt(client)
        first = _post_close(client)
        assert first.status_code == 200, first.text
        db.expire_all()
        first_move_ids = {
            row.id for row in db.query(AccountMove).filter(
                AccountMove.source_type == "period_close").all()
        }
        assert len(first_move_ids) == 1

        response = _post_close(client, force=True)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ok"
        assert result["period_close"]["status"] == "ok"
        assert result["period_close"]["voucher_posted"] is True
        assert result["closed_state"]["closed"] is True

        db.expire_all()
        from datetime import date

        from models import Account
        from models_finance import Ledger
        from services.accounting_periods import effective_close_moves
        ledger = db.query(Ledger).join(
            Account, Ledger.code == Account.code).filter(
            Account.id == get_account_id()).one()
        effective = effective_close_moves(
            db, ledger.id, date(2026, 6, 1), date(2026, 7, 1))
        assert len(effective) == 1
        assert effective[0].id not in first_move_ids
        reversed_rows = db.query(AccountMove).filter(
            AccountMove.source_type == "period_close",
            AccountMove.is_reversal == True,  # noqa: E712
        ).all()
        assert len(reversed_rows) == 1
        assert _preview(client)["can_close"] is True

    def test_强制重算提交前复核失败_旧结转与期间状态完整回滚(
            self, client, db, monkeypatch):
        _clean_sale_receipt(client)
        first = _post_close(client)
        assert first.status_code == 200, first.text
        before = _fingerprint(db)
        db.expire_all()
        active_before = db.query(AccountMove).filter(
            AccountMove.source_type == "period_close",
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert len(active_before) == 1
        review = _preview(client)["force_review"]
        assert review["can_force"] is True
        original = month_end_mod.evaluate_month_end_release
        calls = {"count": 0}

        def flaky(db_, account_id, period, *, business=None):
            calls["count"] += 1
            if calls["count"] >= 2:
                return {
                    "release_conditions": {"ready": False, "blockers": []},
                    "blockers": [{
                        "code": "OBSERVATION_BLOCKED",
                        "message": "无法解释的内部差异：模拟强制重算提交前复核失败",
                        "source": "services.observation_period.evaluate_release_conditions",
                        "condition": CONDITION_UNEXPLAINED_DIFFERENCE,
                        "condition_label": "无法解释的内部差异",
                        "item_keys": ["simulated"],
                        "items": [],
                        "enforced": True,
                    }],
                    "business": business,
                }
            return original(db_, account_id, period, business=business)

        monkeypatch.setattr(month_end_mod, "evaluate_month_end_release", flaky)

        response = _post_close(client, force=True, force_review=review)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["data"]["stage"] == "pre_commit"
        assert "提交前复核失败" in error["data"]["details"]
        assert calls["count"] == 2

        assert _fingerprint(db) == before
        db.expire_all()
        active_after = db.query(AccountMove).filter(
            AccountMove.source_type == "period_close",
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert [row.id for row in active_after] == [active_before[0].id]
        periods = _period_rows(db)
        assert len(periods) == 1 and periods[0].state == "closed"


class TestNoPnlAndBankGate:
    def test_没有损益可结转_仍写入期间关闭状态且不制造零金额凭证(self, client, db):
        preview = _preview(client)
        assert preview["can_close"] is True, preview["blockers"]
        assert preview["blockers"] == []

        response = _post_close(client)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ok"
        assert result["period_close"]["status"] == "ok"
        assert result["period_close"]["voucher_posted"] is False
        assert result["closed_state"]["closed"] is True

        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
        periods = _period_rows(db)
        assert len(periods) == 1
        assert periods[0].state == "closed"

        after = _preview(client)
        assert after["closed_state"]["closed"] is True
        assert after["closed_state"]["label"] == "已月结"
        assert after["can_close"] is True

    def test_BR12_仅缺外部调节表显示未对账不阻断(self, client, db):
        h = _h()
        api_create_bank_account(client, h)

        preview = _preview(client)
        bank = preview["bank_reconciliation"]
        assert bank["state"] == "not_started"
        assert bank["all_confirmed"] is False
        assert bank["blocking"] is False
        bank_row = _by_key(preview["reconciliation"])["bank_reconciliation"]
        assert bank_row["state"] == "not_started"
        assert bank_row["state_label"] == "未对账"
        assert preview["can_close"] is True
        assert preview["blockers"] == []

        response = _post_close(client)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "ok"

    def test_BR12_已有调节表未确认仍阻断并写明原因(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        db.add(BankReconciliation(
            bank_account_id=bank_id,
            account_id=get_account_id(),
            period="2026-06",
            status="draft",
        ))
        db.commit()
        db.expire_all()

        preview = _preview(client)
        assert preview["can_close"] is False
        bank_blocker = next(
            blocker for blocker in preview["blockers"]
            if "银行对账" in blocker["message"]
        )
        assert bank_blocker["code"] == "VALIDATION_ERROR"
        assert "银行对账未完成" in bank_blocker["message"]
        assert "draft" in bank_blocker["message"]
        assert preview["reconciliation"]["release_conditions"]["blocking_enabled"] is True
        month_end_row = _by_key(preview["reconciliation"])["month_end"]
        assert month_end_row["state"] == "blocked"
        assert "银行对账未完成" in month_end_row["note"]

        before = _fingerprint(db)
        response = _post_close(client)
        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "MONTH_END_PRECHECK_FAILED"
        assert "银行对账未完成" in error["data"]["details"]

        assert _fingerprint(db) == before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
        assert _period_rows(db) == []
        assert _preview(client)["closed_state"]["closed"] is False
