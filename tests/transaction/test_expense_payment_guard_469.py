"""事务层测试：#469 已冲红费用禁止直接付款（缺陷 7）。

命令层验证：普通付款与分摊付款走同一有效性检查，拒绝不留半笔记录；
先付款后冲费用时返回仍需处理的资金并登记待核待办，冲红付款后消除。
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from commands.bank_commands import CreateBankAccount, CreateBankTransaction
from commands.base import dispatch
from commands.cash_commands import (
    CreateExpense, CreatePayment, ReverseExpense, ReversePayment, prepare_payment,
)
from errors import BusinessError, ErrorCode
from models import BankAccount, BankTransaction, Expense, Payment
from models_finance import AccountMove
from schemas.bank import BankAccountCreate, BankTransactionCreate
from schemas.expense import ExpenseCreate
from schemas.payment import PaymentCreate
from services.business_todos import list_business_todos


def _seed_bank(db):
    tag = uuid.uuid4().hex[:8]
    account = dispatch(CreateBankAccount(
        account_id=1, operator="user",
        data=BankAccountCreate(bank_name="虚构付款校验银行",
                               account_number=f"469-{tag}", balance=Decimal("0")),
    ), db)
    bank_id = account.id if hasattr(account, "id") else account["id"]
    dispatch(CreateBankTransaction(
        account_id=1, operator="user",
        data=BankTransactionCreate(
            bank_account_id=bank_id, transaction_type="inflow",
            amount=Decimal("1000.00"), transaction_date=datetime(2026, 1, 1),
            description="虚构入金", client_request_id_l1=f"469-fund-{tag}",
        ),
    ), db)
    return bank_id


def _create_expense(db, amount="100.00", day=datetime(2026, 10, 5)):
    result = dispatch(CreateExpense(
        account_id=1, operator="user",
        expense=ExpenseCreate(
            category="办公用品", functional_category="管理费用",
            amount=Decimal(amount), expense_date=day,
            payment_method="company",
            description=f"虚构付款校验费用-{uuid.uuid4().hex[:8]}",
        ),
    ), db)
    return result["entity_id"]


def _payment_data(expense_id, bank_id, *, amount="100.00",
                  day=datetime(2026, 10, 5), allocations=None):
    return PaymentCreate(
        payment_type="expense", related_entity_type="expense",
        related_entity_id=expense_id, amount=Decimal(amount),
        withholding_tax_amount=Decimal("0"), payment_method="company",
        payment_date=day, description=f"虚构费用付款-{uuid.uuid4().hex[:8]}",
        bank_account_id=bank_id, expense_allocations=allocations,
    )


def _counts(db):
    return (
        db.query(Payment).count(),
        db.query(BankTransaction).count(),
        db.query(AccountMove).filter(AccountMove.source_type == "payment").count(),
    )


def _bank_balance(db, bank_id):
    db.expire_all()
    return Decimal(str(db.query(BankAccount).filter(BankAccount.id == bank_id).one().balance_l4))


class TestExpensePaymentGuardTransaction:
    def test_ordinary_payment_on_reversed_expense_rejected_before_writes(self, db):
        """已冲红费用普通付款在写库前拒绝，不留付款/流水/凭证。"""
        bank_id = _seed_bank(db)
        expense_id = _create_expense(db)
        dispatch(ReverseExpense(account_id=1, operator="user", expense_id=expense_id), db)
        db.commit()
        before = _counts(db)
        before_balance = _bank_balance(db, bank_id)

        with pytest.raises(BusinessError) as exc:
            dispatch(CreatePayment(account_id=1, operator="user",
                                   data=_payment_data(expense_id, bank_id)), db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "已冲红" in exc.value.message and "不能付款" in exc.value.message

        db.rollback()
        assert _counts(db) == before
        assert _bank_balance(db, bank_id) == before_balance

    def test_allocation_and_ordinary_payment_share_same_validity_check(self, db):
        """普通付款与分摊付款（含非主费用已冲红）返回同一错误，均不落库。"""
        bank_id = _seed_bank(db)
        expense_id = _create_expense(db)
        other_id = _create_expense(db, day=datetime(2026, 10, 6))
        dispatch(ReverseExpense(account_id=1, operator="user", expense_id=expense_id), db)
        db.commit()
        before = _counts(db)

        recipes = [
            _payment_data(expense_id, bank_id),
            _payment_data(expense_id, bank_id,
                          allocations=[{"expense_id": expense_id, "amount": "100.00"}]),
            _payment_data(other_id, bank_id, allocations=[
                {"expense_id": other_id, "amount": "60.00"},
                {"expense_id": expense_id, "amount": "40.00"},
            ]),
        ]
        errors = []
        for recipe in recipes:
            with pytest.raises(BusinessError) as exc:
                dispatch(CreatePayment(account_id=1, operator="user", data=recipe), db)
            errors.append(exc.value)
            db.rollback()

        assert [error.code for error in errors] == [ErrorCode.VALIDATION_ERROR] * 3
        assert len({error.message for error in errors}) == 1
        assert _counts(db) == before

    def test_prepare_payment_dry_run_rejects_reversed_expense(self, db):
        """MCP 预演与正式执行共用 prepare_payment：预演同样拒绝已冲红费用。"""
        bank_id = _seed_bank(db)
        expense_id = _create_expense(db)
        dispatch(ReverseExpense(account_id=1, operator="user", expense_id=expense_id), db)
        db.commit()

        with pytest.raises(BusinessError) as exc:
            prepare_payment(db, 1, _payment_data(expense_id, bank_id))
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "已冲红" in exc.value.message and "不能付款" in exc.value.message

    def test_reverse_paid_expense_reports_pending_and_clears_after_payment_reversal(self, db):
        """先付款后冲费用：返回待处理资金并登记待核；冲红付款后待核消除、余额复原。"""
        bank_id = _seed_bank(db)
        expense_id = _create_expense(db)
        paid = dispatch(CreatePayment(account_id=1, operator="user",
                                      data=_payment_data(expense_id, bank_id)), db)
        payment_id = paid["entity_id"]
        db.commit()
        assert _bank_balance(db, bank_id) == Decimal("900.00")

        result = dispatch(ReverseExpense(account_id=1, operator="user",
                                         expense_id=expense_id), db)
        db.commit()
        data = result["data"]
        assert data["pending_funds"] == "100.00"
        assert [item["id"] for item in data["pending_payments"]] == [payment_id]
        assert "仍需处理" in result["summary"]
        assert "reverse_payment" in result["ai_hint"]
        assert _bank_balance(db, bank_id) == Decimal("900.00")
        assert db.get(Expense, expense_id).is_reversed is True

        tasks = list_business_todos(db, 1, date(2026, 10, 24))["items"]
        todo = next(task for task in tasks
                    if task["key"] == f"expense_pending_payment:{expense_id}")
        assert todo["kind"] == "reversed_expense_payment"
        assert todo["route"] == "/funds/transactions?tab=payment"
        assert todo["source"]["payment_ids"] == [payment_id]
        assert todo["source"]["amount"] == "100.00"

        dispatch(ReversePayment(account_id=1, operator="user", payment_id=payment_id), db)
        db.commit()
        assert _bank_balance(db, bank_id) == Decimal("1000.00")
        tasks_after = list_business_todos(db, 1, date(2026, 10, 24))["items"]
        assert not any(task["key"] == f"expense_pending_payment:{expense_id}"
                       for task in tasks_after)

    def test_unpaid_expense_reversal_has_no_pending_funds(self, db):
        """反向用例：未付款费用冲销不产生待处理资金与待核待办。"""
        expense_id = _create_expense(db)
        result = dispatch(ReverseExpense(account_id=1, operator="user",
                                         expense_id=expense_id), db)
        db.commit()
        assert "pending_payments" not in result["data"]
        assert "pending_funds" not in result["data"]
        tasks = list_business_todos(db, 1, date(2026, 10, 24))["items"]
        assert not any(task["key"] == f"expense_pending_payment:{expense_id}" for task in tasks)
