"""收款路由"""

from datetime import datetime
from fastapi import APIRouter, Body, Depends
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

from database import get_db
from models import Receipt
from schemas.common import OperationResultOut
from schemas.receipt import ReceiptOut, ReceiptListResponse, ReceiptListSummary
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from services.cash_entry import build_receipt
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from utils.period import month_start, next_month_start
from crud.finance import list_receipts, count_receipts, get_receipt
from commands.base import dispatch
from commands.cash_commands import CreateReceipt, ReverseReceipt

router = APIRouter()


@router.get("", response_model=ReceiptListResponse)
def get_receipts(
    pag: Pagination = Depends(),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """获取收款记录列表；合计由查询侧聚合整个账套，不受分页影响（#180）"""
    items = list_receipts(db, account_id, skip=pag.skip, limit=pag.limit)
    total = count_receipts(db, account_id)
    base = db.query(sqlfunc.coalesce(sqlfunc.sum(Receipt.amount_l1), 0)).filter(
        Receipt.account_id == account_id)
    amount_total = _d(base.scalar()).quantize(Q2, rounding=ROUND_HALF_UP)
    now = datetime.now()
    month_start_dt = datetime.combine(month_start(now.date()), datetime.min.time())
    next_month_dt = datetime.combine(next_month_start(now.date()), datetime.min.time())
    month_total = _d(base.filter(
        Receipt.receipt_date_l1 >= month_start_dt,
        Receipt.receipt_date_l1 < next_month_dt,
    ).scalar()).quantize(Q2, rounding=ROUND_HALF_UP)
    return ReceiptListResponse(
        total=total, items=[ReceiptOut.model_validate(r) for r in items],
        summary=ReceiptListSummary(amount_total=amount_total, month_total=month_total),
    )


@router.get("/{receipt_id}", response_model=ReceiptOut)
def get_receipt_by_id(
    receipt_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """获取单条收款记录"""
    return ReceiptOut.model_validate(get_receipt(db, account_id, receipt_id))


@router.post("", response_model=OperationResultOut, response_model_exclude_unset=True)
def create_receipt(
    body: dict = Body(...),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """创建收款记录；输入契约与 MCP 共用 services.cash_entry。"""
    data = build_receipt(body)
    result = dispatch(CreateReceipt(account_id=account_id, operator=operator, data=data), db)
    return result


@router.post("/{receipt_id}/reverse")
def reverse_receipt(
    receipt_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """红冲收款"""
    result = dispatch(ReverseReceipt(account_id=account_id, operator=operator, receipt_id=receipt_id), db)
    return result
