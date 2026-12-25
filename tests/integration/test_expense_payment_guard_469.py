"""集成测试：#469 费用付款｜已冲红费用禁止直接付款（缺陷 7）。

- 已冲红费用无论普通付款还是分摊付款，都由同一有效性检查拒绝；拒绝不生成
  付款、银行流水和凭证。
- 已付费用冲销后返回仍需处理的资金（付款仍有效），并登记待核待办，不静默保留。
- 反向顺序（先付款后冲费用）给出明确处理入口：冲红对应付款后待核消除、余额复原。
"""
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func

from helpers import get_entity_id, make_headers
from models import BankAccount, BankTransaction, Expense, Payment
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="user", account_id=1)


@pytest.fixture(autouse=True)
def _fresh_tables_each_test(fresh_tables):
    """类内每条用例独立账本，避免期初日期重复冲突。"""
    yield


def _seed_bank(client, balance="1000.00"):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构付款校验银行", "account_number": f"6222600000{uuid.uuid4().hex[:8]}",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False,
        "date": "2026-01-01", "bank_balance": balance, "paid_in_capital": balance,
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _create_expense(client, amount="100.00", day="2026-10-05", category="办公用品"):
    response = client.post("/api/expenses", json={
        "payment_method": "company", "payment_status": "unpaid",
        "category": category, "functional_category": "管理费用",
        "amount": amount, "expense_date": day,
        "description": f"虚构付款校验费用-{uuid.uuid4().hex[:8]}",
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _pay(client, expense_id, amount, bank_id, *, allocations=None,
         payment_date="2026-10-05", payment_type="expense", related_type="expense"):
    payload = {
        "withholding_tax_amount": 0,
        "payment_type": payment_type,
        "related_entity_type": related_type,
        "related_entity_id": expense_id,
        "amount": amount,
        "payment_method": "company",
        "bank_account_id": bank_id,
        "payment_date": payment_date,
        "description": f"虚构费用付款-{uuid.uuid4().hex[:8]}",
    }
    if allocations is not None:
        payload["expense_allocations"] = allocations
    return client.post("/api/payments", json=payload, headers=H)


def _error_body(resp):
    payload = resp.json()
    if "error" in payload:
        return payload["error"]
    entity = payload.get("entity") or {}
    assert "error" in entity, f"错误响应结构变化：{payload}"
    return entity["error"]


def _snapshot(db, bank_id):
    db.expire_all()
    return {
        "payments": db.query(Payment).count(),
        "bank_txs": db.query(BankTransaction).count(),
        "payment_moves": db.query(AccountMove).filter(
            AccountMove.source_type == "payment").count(),
        "expense_moves": db.query(AccountMove).filter(
            AccountMove.source_type == "expense").count(),
        "bank_balance": Decimal(str(db.query(BankAccount).filter(
            BankAccount.id == bank_id).one().balance_l4)),
    }


def _payable_credit_minus_debit(db):
    debit, credit = db.query(
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code == "2202").one()
    return (Decimal(str(credit)) - Decimal(str(debit))).quantize(Decimal("0.01"))


def _todos(client, as_of="2026-10-24"):
    response = client.get("/api/business-todos", params={"as_of": as_of}, headers=H)
    assert response.status_code == 200, response.text
    return response.json()["items"]


class TestReversedExpensePaymentGuard:
    def test_reversed_expense_ordinary_payment_rejected_without_side_effects(self, client, db):
        """已冲红费用直接登记普通付款被拒，不生成付款、银行流水和凭证。"""
        bank_id = _seed_bank(client)
        expense_id = _create_expense(client)
        reversed_resp = client.post(f"/api/expenses/{expense_id}/reverse", headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        before = _snapshot(db, bank_id)

        response = _pay(client, expense_id, "100.00", bank_id)
        assert response.status_code == 422, response.text
        error = _error_body(response)
        assert error["code"] == "VALIDATION_ERROR", error
        assert "已冲红" in error["message"] and "不能付款" in error["message"], error

        assert _snapshot(db, bank_id) == before
        assert db.query(Payment).count() == 0
        assert db.get(Expense, expense_id).payment_status == "unpaid"

    def test_ordinary_and_allocation_payments_share_same_validity_check(self, client, db):
        """普通付款与分摊付款（含非主费用已冲红）走同一检查，错误文案一致且不落库。"""
        bank_id = _seed_bank(client)
        expense_id = _create_expense(client)
        other_id = _create_expense(client, day="2026-10-06", category="水电")
        assert client.post(f"/api/expenses/{expense_id}/reverse", headers=H).status_code == 200
        before = _snapshot(db, bank_id)

        ordinary = _pay(client, expense_id, "100.00", bank_id)
        allocation = _pay(client, expense_id, "100.00", bank_id,
                          allocations=[{"expense_id": expense_id, "amount": "100.00"}])
        mixed = _pay(client, other_id, "100.00", bank_id, allocations=[
            {"expense_id": other_id, "amount": "60.00"},
            {"expense_id": expense_id, "amount": "40.00"},
        ])
        for response in (ordinary, allocation, mixed):
            assert response.status_code == 422, response.text
            error = _error_body(response)
            assert error["code"] == "VALIDATION_ERROR", error
            assert "已冲红" in error["message"] and "不能付款" in error["message"], error
        assert _error_body(ordinary)["message"] == _error_body(allocation)["message"]
        assert _error_body(ordinary)["message"] == _error_body(mixed)["message"]

        assert _snapshot(db, bank_id) == before
        assert db.query(Payment).count() == 0

    def test_reversing_paid_expense_reports_pending_funds_and_registers_todo(self, client, db):
        """先付款后冲费用：冲销结果列出仍需处理的付款，登记待核；冲红付款后消除。"""
        bank_id = _seed_bank(client)
        expense_id = _create_expense(client)
        paid = _pay(client, expense_id, "100.00", bank_id)
        assert paid.status_code == 200, paid.text
        payment_id = get_entity_id(paid.json())
        assert _snapshot(db, bank_id)["bank_balance"] == Decimal("900.00")

        reversed_resp = client.post(f"/api/expenses/{expense_id}/reverse", headers=H)
        assert reversed_resp.status_code == 200, reversed_resp.text
        result = reversed_resp.json()
        data = result["data"]
        assert data["is_reversed"] is True
        assert data["pending_funds"] == "100.00"
        assert [item["id"] for item in data["pending_payments"]] == [payment_id]
        pending = data["pending_payments"][0]
        assert pending["amount"] == "100.00"
        assert pending["mcp_tool"] == "reverse_payment"
        assert "冲销" in pending["ui_entry"]
        assert "仍需处理" in result["summary"]
        assert "100.00" in result["summary"]
        assert "reverse_payment" in result["ai_hint"]

        # 付款仍有效，银行与付款凭证不自动回退；2202 形成借方 100 元待核余额
        db.expire_all()
        assert _snapshot(db, bank_id)["bank_balance"] == Decimal("900.00")
        assert db.get(Expense, expense_id).is_reversed is True
        assert db.query(Payment).filter(Payment.id == payment_id).one().amount_l1 == Decimal("100.00")
        assert _payable_credit_minus_debit(db) == Decimal("-100.00")

        todo = next(row for row in _todos(client)
                    if row["key"] == f"expense_pending_payment:{expense_id}")
        assert todo["kind"] == "reversed_expense_payment"
        assert todo["route"] == "/funds/transactions?tab=payment"
        assert todo["source"]["payment_ids"] == [payment_id]
        assert todo["source"]["amount"] == "100.00"

        # 明确处理入口：冲红对应付款后待核消除、银行余额复原
        reversed_payment = client.post(f"/api/payments/{payment_id}/reverse", headers=H)
        assert reversed_payment.status_code == 200, reversed_payment.text
        db.expire_all()
        assert _snapshot(db, bank_id)["bank_balance"] == Decimal("1000.00")
        assert _payable_credit_minus_debit(db) == Decimal("0.00")
        assert not any(row["key"] == f"expense_pending_payment:{expense_id}"
                       for row in _todos(client))

    def test_reversing_unpaid_expense_reports_no_pending_funds(self, client, db):
        """未付款费用冲销不应出现待处理资金或待核待办。"""
        expense_id = _create_expense(client)
        response = client.post(f"/api/expenses/{expense_id}/reverse", headers=H)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["data"]["is_reversed"] is True
        assert "pending_payments" not in result["data"]
        assert "pending_funds" not in result["data"]
        assert "仍需处理" not in result["summary"]
        assert not any(row["key"] == f"expense_pending_payment:{expense_id}"
                       for row in _todos(client))

    def test_active_expense_ordinary_payment_still_works(self, client, db):
        """正常对照：未冲红费用仍可正常登记普通付款并更新付款状态。"""
        bank_id = _seed_bank(client)
        expense_id = _create_expense(client)
        response = _pay(client, expense_id, "100.00", bank_id)
        assert response.status_code == 200, response.text
        db.expire_all()
        assert _snapshot(db, bank_id)["bank_balance"] == Decimal("900.00")
        assert db.get(Expense, expense_id).payment_status == "paid"
