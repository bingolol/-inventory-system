"""#464 期间锁：月结后禁止向原月写入冲销和期初，反月结走有审计记录的重开路径。"""
import pytest

from errors import BusinessError, ErrorCode
from factories import api_create_bank_account
from helpers import get_account_id, get_entity_id
from models import (
    BankAccount, Expense, Inventory, OpeningBalance, OperationLog, Payment,
    PurchaseOrder, Receipt, SaleOrder,
)
from models_finance import AccountMove, AccountPeriod, Ledger
from tests.integration.test_opening_balance_inventory_items import _opening
from tests.integration.test_payment_installments import (
    _create_expense, _pay, _seed_bank,
)
from tests.integration.test_sale_items_edit import _create, _h, _seed_stock
from test_support.auth import TEST_ADMIN_USERNAME


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _close(client, month):
    response = client.post("/api/finance/month-close", headers=_h(),
                           json={"period": month, "require_confirm": True})
    assert response.status_code == 200, response.text
    return response


def _preview(client, month):
    response = client.get("/api/finance/month-close/preview", headers=_h(),
                          params={"period": month})
    assert response.status_code == 200, response.text
    return response.json()["closed_state"]


def _ledger(db):
    return db.query(Ledger).filter(Ledger.code == "test").one()


def _snapshot(db):
    """拒绝前后必须完全一致的状态：库存、资金、凭证、收付款、期初与期间状态。"""
    db.expire_all()
    ledger = _ledger(db)
    return {
        "stock": [(row.product_id, row.quantity_l4, str(row.total_value_l4))
                  for row in db.query(Inventory).order_by(Inventory.product_id)],
        "banks": [(row.id, str(row.balance_l4))
                  for row in db.query(BankAccount).order_by(BankAccount.id)],
        "moves": [(m.id, m.source_type, bool(m.is_reversal), str(m.date_l1))
                  for m in db.query(AccountMove)
                  .filter(AccountMove.ledger_id == ledger.id)
                  .order_by(AccountMove.id)],
        "receipts": db.query(Receipt).count(),
        "payments": db.query(Payment).count(),
        "expenses": db.query(Expense).count(),
        "opening_balances": db.query(OpeningBalance).count(),
        "periods": [(p.name, p.state, bool(p.cost_closed), bool(p.profit_closed))
                    for p in db.query(AccountPeriod).order_by(AccountPeriod.id)],
    }


def _assert_closed_rejected(response, action):
    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "PERIOD_CLOSED", error
    assert error["data"]["action"] == action, error
    assert "已月结" in error["message"], error["message"]


class TestClosedMonthRejectsCorrections:
    def test_closed_sale_cancel_rejected_and_state_unchanged(self, client, db):
        order_id, _, _ = _create(client)
        _close(client, "2026-06")
        before = _snapshot(db)
        bs_before = client.get("/api/financial-reports/balance-sheet?date=2026-12-31",
                               headers=_h()).json()

        response = client.post(f"/api/sales/{order_id}/cancel", headers=_h())

        _assert_closed_rejected(response, "取消订单")
        assert _error(response)["data"]["period"] == "2026-06"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, order_id).status == "completed"
        bs_after = client.get("/api/financial-reports/balance-sheet?date=2026-12-31",
                              headers=_h()).json()
        assert bs_before["period_profit"] == bs_after["period_profit"] == 0.0
        assert bs_before["inventory"] == bs_after["inventory"] == 9900.0
        assert _preview(client, "2026-06")["closed"] is True

    def test_closed_sale_status_change_via_command_layer_rejected(self, client, db):
        """H1：命令层直调 UpdateOrderFields 改销售单状态也受期间锁约束，不能绕开专用取消入口。"""
        from commands.base import dispatch
        from commands.orders._order import UpdateOrderFields

        order_id, _, _ = _create(client)
        _close(client, "2026-06")
        before = _snapshot(db)

        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateOrderFields(
                account_id=get_account_id(), operator=TEST_ADMIN_USERNAME,
                order_type="sale", order_id=order_id, status="cancelled",
            ), db)
        assert caught.value.code == ErrorCode.PERIOD_CLOSED
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, order_id).status == "completed"

    def test_closed_purchase_cancel_rejected_and_state_unchanged(self, client, db):
        _seed_stock(client)
        db.expire_all()
        order_id = db.query(PurchaseOrder).one().id
        _close(client, "2026-06")
        before = _snapshot(db)

        response = client.post(f"/api/purchases/{order_id}/cancel", headers=_h())

        _assert_closed_rejected(response, "取消订单")
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(PurchaseOrder, order_id).status == "completed"

    def test_closed_receipt_reverse_rejected_and_state_unchanged(self, client, db):
        order_id, _, _ = _create(client)
        bank_id, _ = api_create_bank_account(client, _h())
        created = client.post("/api/receipts", headers=_h(), json={
            "receipt_method": "company", "sale_order_id": order_id,
            "amount": "202.00", "receipt_date": "2026-06-08",
            "bank_account_id": bank_id,
        })
        assert created.status_code == 200, created.text
        receipt_id = get_entity_id(created.json())
        _close(client, "2026-06")
        before = _snapshot(db)

        response = client.post(f"/api/receipts/{receipt_id}/reverse", headers=_h())

        _assert_closed_rejected(response, "红冲收款")
        db.expire_all()
        assert _snapshot(db) == before

    def test_closed_payment_reverse_rejected_and_state_unchanged(self, client, db):
        bank_id = _seed_bank(client)
        expense_id = _create_expense(client)
        created = _pay(client, expense_id, "100", bank_id=bank_id)
        assert created.status_code == 200, created.text
        payment_id = get_entity_id(created.json())
        _close(client, "2026-10")
        before = _snapshot(db)

        response = client.post(f"/api/payments/{payment_id}/reverse", headers=_h())

        _assert_closed_rejected(response, "红冲付款")
        db.expire_all()
        assert _snapshot(db) == before

    def test_closed_expense_reverse_rejected_and_state_unchanged(self, client, db):
        expense_id = _create_expense(client)
        _close(client, "2026-10")
        before = _snapshot(db)

        response = client.post(f"/api/expenses/{expense_id}/reverse", headers=_h())

        _assert_closed_rejected(response, "红冲费用")
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(Expense, expense_id).is_reversed is False

    def test_closed_opening_balance_rejected_and_state_unchanged(self, client, db):
        _create_expense(client)
        _close(client, "2026-10")
        before = _snapshot(db)

        response = _opening(client, _h(), date="2026-10-01", bank_balance="500",
                            paid_in_capital="500", force=True)

        _assert_closed_rejected(response, "补记期初余额")
        db.expire_all()
        assert _snapshot(db) == before
        assert client.get("/api/financial-reports/balance-sheet?date=2026-10-31",
                          headers=_h()).json()["monetary_funds"] == 0.0


class TestClosedMonthBypassRoutes:
    def test_closed_sale_empty_items_and_notes_rejected(self, client, db):
        order_id, _, _ = _create(client)
        _close(client, "2026-06")
        before = _snapshot(db)

        response = client.put(f"/api/sales/{order_id}", headers=_h(), json={"items": []})

        _assert_closed_rejected(response, "修改订单明细")
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, order_id).status == "completed"

        notes = client.put(f"/api/sales/{order_id}", headers=_h(), json={"notes": "只改备注"})
        _assert_closed_rejected(notes, "修改订单状态")
        db.expire_all()
        assert _snapshot(db) == before

    def test_closed_purchase_edit_and_status_change_rejected(self, client, db):
        _seed_stock(client)
        db.expire_all()
        order = db.query(PurchaseOrder).one()
        order_id, product_id = order.id, order.items[0].product_id
        _close(client, "2026-06")
        before = _snapshot(db)

        empty = client.put(f"/api/purchases/{order_id}", headers=_h(), json={"items": []})
        _assert_closed_rejected(empty, "修改订单明细")
        lines = client.put(f"/api/purchases/{order_id}", headers=_h(), json={
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "50.00",
                       "tax_rate": "0.01"}],
        })
        _assert_closed_rejected(lines, "修改订单明细")
        db.expire_all()
        assert _snapshot(db) == before

        order = db.get(PurchaseOrder, order_id)
        db.load_history((order, {"status": "pending"}))
        completed = client.put(f"/api/purchases/{order_id}", headers=_h(),
                               json={"status": "completed"})
        _assert_closed_rejected(completed, "修改订单状态")
        db.expire_all()
        assert db.get(PurchaseOrder, order_id).status == "pending"
        assert db.query(AccountMove).filter_by(source_type="purchase_order").count() == 1

    def test_closed_restore_order_rejected(self, client, db):
        order_id, _, _ = _create(client)
        cancelled = client.post(f"/api/sales/{order_id}/cancel", headers=_h())
        assert cancelled.status_code == 200, cancelled.text
        _close(client, "2026-06")
        before = _snapshot(db)

        response = client.put(f"/api/sales/{order_id}", headers=_h(),
                              json={"status": "completed"})

        _assert_closed_rejected(response, "恢复订单")
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, order_id).status == "cancelled"

    def test_closed_confirm_suspended_order_rejected(self, client, db, monkeypatch):
        from datetime import timedelta
        from factories import ensure_test_product
        from policy import business_date as business_date_policy
        from tests.integration.test_issue_83_future_date_suspension import (
            _future_date, _post_invoice, _sale_payload,
        )

        future = _future_date(40)
        product_id = ensure_test_product(get_account_id())
        payload = _sale_payload(product_id, future)
        payload.update({"tax_rate": "0.01", "tax_amount": "10.00",
                        "amount_with_tax": "1010.00"})
        payload["items"] = [{"product_id": product_id, "quantity": 10,
                             "unit_price": "100.00", "tax_rate": "0.01"}]
        created = _post_invoice(client, payload)
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["related_order_id"]
        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        _close(client, future.strftime("%Y-%m"))
        before = _snapshot(db)

        response = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=_h())

        _assert_closed_rejected(response, "确认挂起订单")
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, order_id).status == "suspended"

    def test_mcp_cancel_rejected_in_closed_period(self, client, db):
        order_id, _, _ = _create(client)
        _close(client, "2026-06")

        from mcp_server import tools
        identity = tools.get_connection_context({})["identity"]
        tools.set_current_account({"account_id": get_account_id(),
                                   "instance_id": identity["instance_id"]})
        with pytest.raises(BusinessError) as caught:
            tools.cancel_sale_order({"order_id": order_id})
        assert caught.value.code == ErrorCode.PERIOD_CLOSED
        db.expire_all()
        assert db.get(SaleOrder, order_id).status == "completed"


class TestPurchaseOnlyMonthLock:
    def test_purchase_only_month_closed_without_zero_voucher_and_locked(self, client, db):
        _seed_stock(client)
        db.expire_all()
        order_id = db.query(PurchaseOrder).one().id

        _close(client, "2026-06")

        state = _preview(client, "2026-06")
        assert state["closed"] is True and state["label"] == "已月结"
        ledger = _ledger(db)
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == "period_close",
        ).count() == 0, "无损益月份不得制造零金额结转凭证"
        row = db.query(AccountPeriod).filter(
            AccountPeriod.ledger_id == ledger.id,
            AccountPeriod.name == "2026-06",
        ).one()
        assert row.state == "closed"
        before = _snapshot(db)

        cancel = client.post(f"/api/purchases/{order_id}/cancel", headers=_h())
        _assert_closed_rejected(cancel, "取消订单")
        expense = client.post("/api/expenses", headers=_h(), json={
            "functional_category": "管理费用", "payment_status": "unpaid",
            "category": "房租", "amount": "100.00", "expense_date": "2026-06-15",
            "payment_method": "company", "description": "虚构月结后费用",
        })
        assert expense.status_code == 409, expense.text
        assert _error(expense)["code"] == "PERIOD_CLOSED"
        db.expire_all()
        assert _snapshot(db) == before


class TestReopenPeriodWithAudit:
    def test_reopen_allows_correction_and_reclose_locks_again(self, client, db):
        order_id, _, _ = _create(client)
        _close(client, "2026-06")
        assert client.post(f"/api/sales/{order_id}/cancel", headers=_h()).status_code == 409

        reopened = client.post("/api/finance/month-close/reopen", headers=_h(), json={
            "period": "2026-06", "reason": "更正 6 月销售取消",
        })
        assert reopened.status_code == 200, reopened.text
        body = reopened.json()
        assert body["status"] == "reopened" and body["closed"] is False
        assert len(body["reversed_vouchers"]) == 1

        db.expire_all()
        log = db.query(OperationLog).filter(
            OperationLog.operation == "reopen",
            OperationLog.entity_type == "accounting_period",
        ).one()
        assert log.operator == TEST_ADMIN_USERNAME
        assert "2026-06" in log.detail and "更正 6 月销售取消" in log.detail
        assert log.business_source["period"] == "2026-06"
        assert log.business_source["reason"] == "更正 6 月销售取消"
        assert _preview(client, "2026-06")["closed"] is False

        corrected = client.post(f"/api/sales/{order_id}/cancel", headers=_h())
        assert corrected.status_code == 200, corrected.text
        db.expire_all()
        assert db.get(SaleOrder, order_id).status == "cancelled"

        reclosed = _close(client, "2026-06")
        assert reclosed.json()["status"] == "ok"
        assert _preview(client, "2026-06")["closed"] is True
        blocked = client.post("/api/expenses", headers=_h(), json={
            "functional_category": "管理费用", "payment_status": "unpaid",
            "category": "房租", "amount": "100.00", "expense_date": "2026-06-20",
            "payment_method": "company", "description": "虚构月结后再次写入",
        })
        assert blocked.status_code == 409, blocked.text
        assert _error(blocked)["code"] == "PERIOD_CLOSED"

    def test_reopen_requires_reason_valid_period_and_closed_period(self, client, db):
        _close(client, "2026-06")
        logs_before = db.query(OperationLog).filter(OperationLog.operation == "reopen").count()

        no_reason = client.post("/api/finance/month-close/reopen", headers=_h(),
                                json={"period": "2026-06", "reason": "   "})
        assert no_reason.status_code == 422, no_reason.text
        assert _error(no_reason)["code"] == "REOPEN_REASON_REQUIRED"

        bad_period = client.post("/api/finance/month-close/reopen", headers=_h(),
                                 json={"period": "2026-6", "reason": "更正"})
        assert bad_period.status_code == 422, bad_period.text
        assert _error(bad_period)["code"] == "VALIDATION_ERROR"

        open_month = client.post("/api/finance/month-close/reopen", headers=_h(),
                                 json={"period": "2026-07", "reason": "更正"})
        assert open_month.status_code == 422, open_month.text
        assert "未月结" in open_month.text

        db.expire_all()
        assert db.query(OperationLog).filter(
            OperationLog.operation == "reopen").count() == logs_before
        assert _preview(client, "2026-06")["closed"] is True


class TestRetryBeatsClosedPeriodGate:
    def test_reverse_receipt_retry_after_close_returns_first_result(self, client, db):
        order_id, _, _ = _create(client)
        bank_id, _ = api_create_bank_account(client, _h())
        created = client.post("/api/receipts", headers=_h(), json={
            "receipt_method": "company", "sale_order_id": order_id,
            "amount": "202.00", "receipt_date": "2026-06-08",
            "bank_account_id": bank_id,
        })
        assert created.status_code == 200, created.text
        receipt_id = get_entity_id(created.json())
        first = client.post(f"/api/receipts/{receipt_id}/reverse", headers=_h())
        assert first.status_code == 200, first.text
        _close(client, "2026-06")

        second = client.post(f"/api/receipts/{receipt_id}/reverse", headers=_h())

        assert second.status_code == 200, second.text
        assert second.json()["reversal_id"] == first.json()["reversal_id"]
