"""银行流水路由"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

from database import get_db
from models import BankTransaction
from schemas.bank import (
    BankTransactionCreate, BankTransactionOut,
    BankTransactionListResponse, BankTransactionListSummary,
)
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from enums import TransactionType
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from uow import unit_of_work
from commands.base import dispatch
from commands.bank_commands import CreateBankTransaction

router = APIRouter()


@router.get("", response_model=BankTransactionListResponse)
def list_bank_transactions(
    bank_account_id: int = Query(..., description="银行账户ID"),
    pag: Pagination = Depends(),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """查询银行流水；流入/流出合计由查询侧对整个账户聚合，不受分页影响（#180）"""
    base_filter = [
        BankTransaction.bank_account_id == bank_account_id,
        BankTransaction.account_id == account_id,
    ]
    query = db.query(BankTransaction).filter(
        *base_filter
    ).order_by(BankTransaction.transaction_date_l1.desc(), BankTransaction.id.desc())
    total = query.count()
    items = query.offset(pag.skip).limit(pag.limit).all()

    def _type_total(transaction_type: str):
        return _d(db.query(sqlfunc.coalesce(sqlfunc.sum(BankTransaction.amount_l1), 0)).filter(
            *base_filter, BankTransaction.transaction_type == transaction_type
        ).scalar()).quantize(Q2, rounding=ROUND_HALF_UP)

    summary = BankTransactionListSummary(
        inflow_total=_type_total(TransactionType.INFLOW),
        outflow_total=_type_total(TransactionType.OUTFLOW),
    )
    try:
        return BankTransactionListResponse(
            total=total, items=[BankTransactionOut.model_validate(t) for t in items],
            summary=summary,
        )
    except Exception as e:
        from errors import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message=f"银行流水数据格式异常: {str(e)}", ai_instruction="STOP_RETRYING. 银行流水数据异常，请检查数据库记录完整性")


@router.post("", response_model=BankTransactionOut)
def create_bank_transaction(
    data: BankTransactionCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """录入银行流水"""
    with unit_of_work(db):
        return dispatch(CreateBankTransaction(
            account_id=account_id,
            operator=operator,
            data=data,
        ), db)
