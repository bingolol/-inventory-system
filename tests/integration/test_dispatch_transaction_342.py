"""#342 派发事务契约：dispatch 自带事务、复合写入作用域可重入。

- 一次 dispatch 一个事务：成功提交、失败回滚自己；
- write_transaction 作用域内的多次 dispatch 共用最外层提交点：
  任一失败，整链一起回滚——这是采购/销售单 PUT 三连派发的原子性来源；
- 无作用域的两次独立 dispatch 各自提交，互不回滚。
"""
import pytest

from commands.base import dispatch
from commands.cash_commands import CreateExpense
from database import SessionLocal
from errors import BusinessError
from models import Expense
from routers._commands import write_transaction
from schemas.expense import ExpenseCreate


def _expense(db, amount='12.34', category='房租'):
    return dispatch(CreateExpense(account_id=1, operator='test', expense=ExpenseCreate(
        functional_category='管理费用', category=category, amount=amount,
        expense_date='2026-07-10', payment_method='company', payment_status='unpaid',
    )), db)


def _expense_count_elsewhere():
    """跨 session 读已提交状态（本 session 的未提交写入对它不可见）。"""
    session = SessionLocal()
    try:
        return session.query(Expense).count()
    finally:
        session.close()


def test_single_dispatch_commits(db, fresh_tables):
    _expense(db)
    assert _expense_count_elsewhere() == 1


def test_failed_dispatch_inside_write_transaction_rolls_back_whole_chain(db, fresh_tables):
    with pytest.raises(BusinessError):
        with write_transaction(db):
            _expense(db)
            _expense(db, category='不存在的费用类别')
    assert _expense_count_elsewhere() == 0


def test_independent_dispatches_commit_and_rollback_individually(db, fresh_tables):
    _expense(db)
    with pytest.raises(BusinessError):
        _expense(db, category='不存在的费用类别')
    assert _expense_count_elsewhere() == 1
