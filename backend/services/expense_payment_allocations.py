"""费用分摊付款：一笔真实付款覆盖多张费用单的持久化与查询。

分摊关系是费用“累计已付”的真相源：与付款凭证逐条 2202 借方行一一对应；
冲红付款时镜像负数行，保留审计并让累计已付可以直接求和。
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select

import models
from lineage import reads, writes
from utils import Q2, _d
from utils.price import ROUND_HALF_UP


# 分摊行金额是费用「累计已付」的真相源，冲红付款按原行镜像负数
@writes(models.ExpensePaymentAllocation.amount_l1)
def create_payment_allocations(db, account_id: int, payment, allocations) -> list:
    """为新建付款写入分摊行；调用方负责在过账前调用，供自动核销解析往来键。"""
    rows = [
        models.ExpensePaymentAllocation(
            account_id=account_id,
            payment_id=payment.id,
            expense_id=item.expense_id,
            amount_l1=_d(item.amount).quantize(Q2, rounding=ROUND_HALF_UP),
        )
        for item in allocations
    ]
    db.add_all(rows)
    db.flush()
    return rows


@reads(models.ExpensePaymentAllocation.amount_l1)
@writes(models.ExpensePaymentAllocation.amount_l1)
def mirror_reversal_allocations(db, account_id: int, payment_id: int,
                                reversal_payment_id: int) -> list:
    """冲红付款时按原分摊镜像负数行，费用累计已付随之回落。"""
    originals = allocation_rows(db, account_id, payment_id)
    rows = [
        models.ExpensePaymentAllocation(
            account_id=account_id,
            payment_id=reversal_payment_id,
            expense_id=row.expense_id,
            amount_l1=-_d(row.amount_l1).quantize(Q2, rounding=ROUND_HALF_UP),
        )
        for row in originals
    ]
    db.add_all(rows)
    db.flush()
    return rows


def allocation_rows(db, account_id: int, payment_id: int) -> list:
    return db.query(models.ExpensePaymentAllocation).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.payment_id == payment_id,
    ).order_by(models.ExpensePaymentAllocation.id.asc()).all()


def allocations_by_payment_ids(db, account_id: int, payment_ids: list[int]) -> dict:
    ids = [int(payment_id) for payment_id in payment_ids]
    if not ids:
        return {}
    rows = db.query(models.ExpensePaymentAllocation).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.payment_id.in_(ids),
    ).order_by(models.ExpensePaymentAllocation.id.asc()).all()
    result: dict[int, list] = {}
    for row in rows:
        result.setdefault(row.payment_id, []).append(row)
    return result


def allocated_amount(db, account_id: int, expense_id: int) -> Decimal:
    """该费用通过分摊付款累计收到的金额（含冲红负数行）。"""
    value = db.query(func.coalesce(func.sum(models.ExpensePaymentAllocation.amount_l1), 0)).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.expense_id == expense_id,
    ).scalar()
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def payment_ids_with_allocations(account_id: int):
    """本账本发生过分摊的付款ID子查询；这些付款由分摊行代表，不再按主费用重复计入。"""
    return select(models.ExpensePaymentAllocation.payment_id).where(
        models.ExpensePaymentAllocation.account_id == account_id,
    )


def allocated_expense_ids(db, account_id: int, payment_id: int) -> list[int]:
    return [expense_id for (expense_id,) in db.query(
        models.ExpensePaymentAllocation.expense_id,
    ).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.payment_id == payment_id,
    ).all()]


def allocated_payment_ids(db, account_id: int, expense_id: int) -> list[int]:
    return [payment_id for (payment_id,) in db.query(
        models.ExpensePaymentAllocation.payment_id,
    ).filter(
        models.ExpensePaymentAllocation.account_id == account_id,
        models.ExpensePaymentAllocation.expense_id == expense_id,
    ).all()]
