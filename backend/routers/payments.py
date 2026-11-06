"""付款路由"""

from datetime import datetime
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

from database import get_db
from models import Payment
from schemas.payment import ExpenseAllocationOut, PaymentCreate, PaymentOut, PaymentListResponse, PaymentListSummary
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from errors import BusinessError, ErrorCode
from uow import unit_of_work
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from utils.period import month_start, next_month_start
from crud.finance import list_payments, count_payments, get_payment
from crud.personal_advances import (
    get_linked_advance,
    linked_advances_by_payment_ids,
)
from services.expense_payment_allocations import (
    allocation_rows,
    allocations_by_payment_ids,
)
from commands.base import dispatch
from commands.cash_commands import CreatePayment, ReversePayment

router = APIRouter()


def _payment_out(payment, advance=None, allocations=None):
    out = PaymentOut.model_validate(payment)
    update = {}
    if advance is not None:
        update["personal_advance_id"] = advance.id
        update["advancer_name"] = advance.advancer_name
    if allocations:
        update["expense_allocations"] = [
            ExpenseAllocationOut.model_validate(row) for row in allocations
        ]
    return out.model_copy(update=update) if update else out


@router.get("", response_model=PaymentListResponse)
def get_payments(
    pag: Pagination = Depends(),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """获取付款记录列表；合计由查询侧聚合整个账套，不受分页影响（#180）"""
    items = list_payments(db, account_id, skip=pag.skip, limit=pag.limit)
    total = count_payments(db, account_id)
    base = db.query(sqlfunc.coalesce(sqlfunc.sum(Payment.amount_l1), 0)).filter(
        Payment.account_id == account_id)
    amount_total = _d(base.scalar()).quantize(Q2, rounding=ROUND_HALF_UP)
    now = datetime.now()
    month_start_dt = datetime.combine(month_start(now.date()), datetime.min.time())
    next_month_dt = datetime.combine(next_month_start(now.date()), datetime.min.time())
    month_total = _d(base.filter(
        Payment.payment_date_l1 >= month_start_dt,
        Payment.payment_date_l1 < next_month_dt,
    ).scalar()).quantize(Q2, rounding=ROUND_HALF_UP)
    payment_ids = [p.id for p in items]
    advances = linked_advances_by_payment_ids(db, account_id, payment_ids)
    allocations = allocations_by_payment_ids(db, account_id, payment_ids)
    return PaymentListResponse(
        total=total, items=[
            _payment_out(p, advances.get(p.id), allocations.get(p.id)) for p in items
        ],
        summary=PaymentListSummary(amount_total=amount_total, month_total=month_total),
    )


@router.get("/{payment_id}", response_model=PaymentOut)
def get_payment_by_id(
    payment_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """获取单条付款记录"""
    payment = get_payment(db, account_id, payment_id)
    return _payment_out(
        payment,
        get_linked_advance(db, account_id, payment_id),
        allocation_rows(db, account_id, payment_id),
    )


@router.post("")
def create_payment(
    data: PaymentCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """创建付款记录"""
    if data.withholding_tax_amount > 0 and data.payment_type != "salary":
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"withholding_tax_amount 仅 payment_type=salary 可用,当前 payment_type={data.payment_type}"},
            ai_instruction="STOP_RETRYING. 代扣个税只在发工资时使用,其他付款类型不应传 withholding_tax_amount。")

    with unit_of_work(db):
        result = dispatch(CreatePayment(account_id=account_id, operator=operator, data=data), db)
    return result


@router.post("/{payment_id}/reverse")
def reverse_payment(
    payment_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """红冲付款"""
    with unit_of_work(db):
        result = dispatch(ReversePayment(account_id=account_id, operator=operator, payment_id=payment_id), db)
    return result
