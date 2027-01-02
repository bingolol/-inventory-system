"""银行流水路由"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

from database import get_db
from models import BankTransaction
from schemas.bank import (
    BankTransactionClassify, BankTransactionCreate, BankTransactionRecognize,
    BankTransactionOut,
    BankTransactionListResponse, BankTransactionListSummary,
)
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from enums import TransactionType
from errors import BusinessError, ErrorCode
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from commands.base import dispatch
from commands.bank_classification_commands import (
    ClassifyBankTransaction, RevokeBankTransactionClassification,
)
from commands.bank_transaction_commands import CreateBankTransaction, RecognizeBankTransaction
from commands.finance_commands import ReverseBankTransaction
from operation_result import OperationResult, EntityType, OperationType
from services.bank_balance import compute_bank_balances
from services.bank_transaction_projection import transaction_payload
from services.bank_source import resolve_bank_sources

router = APIRouter()


@router.get("", response_model=BankTransactionListResponse)
def list_bank_transactions(
    bank_account_id: int = Query(..., description="银行账户ID"),
    pag: Pagination = Depends(),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """查询银行流水；流入/流出合计由查询侧对整个账户聚合，不受分页影响（#180）

    逐笔余额先按该账户全部流水算完再分页，所以同一笔的计算余额不随页码或页大小变化。
    显示顺序是累计顺序的倒序（交易时间→录入时间→账内编号），余额列才逐行递减得下去。
    """
    base_filter = [
        BankTransaction.bank_account_id == bank_account_id,
        BankTransaction.account_id == account_id,
    ]
    query = db.query(BankTransaction).filter(
        *base_filter
    ).order_by(BankTransaction.transaction_date_l1.desc(),
               BankTransaction.created_at.desc(), BankTransaction.id.desc())
    total = query.count()
    items = query.offset(pag.skip).limit(pag.limit).all()

    def _type_total(transaction_type: str):
        return _d(db.query(sqlfunc.coalesce(sqlfunc.sum(BankTransaction.amount_l1), 0)).filter(
            *base_filter, BankTransaction.transaction_type == transaction_type
        ).scalar()).quantize(Q2, rounding=ROUND_HALF_UP)

    try:
        view = compute_bank_balances(db, account_id, bank_account_id)
        authorities = resolve_bank_sources(db, account_id, items)
        summary = BankTransactionListSummary(
            inflow_total=_type_total(TransactionType.INFLOW),
            outflow_total=_type_total(TransactionType.OUTFLOW),
        )
        return BankTransactionListResponse(
            total=total,
            items=[BankTransactionOut.model_validate(
                transaction_payload(db, account_id, t, view, authorities[t.id])) for t in items],
            summary=summary,
        )
    except BusinessError:
        raise
    except Exception:
        # 异常原文不进响应（Error-AP1），与 R2a 语义化出口同形状
        raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message="银行流水数据格式异常", ai_instruction="STOP_RETRYING. 银行流水数据异常，请检查数据库记录完整性")


@router.post("", response_model=BankTransactionOut)
def create_bank_transaction(
    data: BankTransactionCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator)
):
    """录入银行流水"""
    return dispatch(CreateBankTransaction(
        account_id=account_id,
        operator=operator,
        data=data,
    ), db)


@router.post("/{bank_transaction_id}/recognize")
def recognize_bank_transaction(
    bank_transaction_id: int,
    data: BankTransactionRecognize,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """确认已有银行流水的业务性质并生成利息/手续费凭证（关联已有流水，仅生成凭证：

    不新建流水、不改银行余额；金额/日期/账户/方向取流水真相源，请求不可传入）
    """
    return dispatch(RecognizeBankTransaction(
        account_id=account_id,
        operator=operator,
        bank_transaction_id=bank_transaction_id,
        data=data,
    ), db)


@router.post("/{bank_transaction_id}/reverse")
def reverse_bank_transaction(
    bank_transaction_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """红冲银行流水：只 dispatch，凭证冲红与审计由命令层落（reverse_journal 不在路由层直调）"""
    dispatch(ReverseBankTransaction(
        account_id=account_id,
        operator=operator,
        bank_transaction_id=bank_transaction_id,
    ), db)

    op = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.BANK_ENTRY,
        entity_id=bank_transaction_id,
        summary=f"银行流水 #{bank_transaction_id} 已红冲",
        ai_hint="银行流水已冲红，原记录保留（审计可追溯）。",
        data={"bank_transaction_id": bank_transaction_id, "is_reversed": True},
        changes={}, success=True)
    return op.to_dict()


@router.post("/{bank_transaction_id}/classify")
def classify_bank_transaction(
    bank_transaction_id: int,
    data: BankTransactionClassify,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """认领这笔流水属于现金流量表的哪一行。

    系统不猜归属：没有关联单据、对方科目或人工认领的流水不进任何行，只进
    待确认清单。本接口是认领动作，认领后该流水从此有明确依据。
    认领记在独立表（含依据、认领人、时间），流水表保持完全不可变。
    """
    return dispatch(ClassifyBankTransaction(
        account_id=account_id,
        operator=operator,
        bank_transaction_id=bank_transaction_id,
        data=data,
    ), db)


@router.delete("/{bank_transaction_id}/classify")
def revoke_bank_transaction_classification(
    bank_transaction_id: int,
    reason: str = Query("", description="撤销原因"),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """撤销分类认领：该流水重新回到待确认。"""
    return dispatch(RevokeBankTransactionClassification(
        account_id=account_id,
        operator=operator,
        bank_transaction_id=bank_transaction_id,
        reason=reason,
    ), db)
