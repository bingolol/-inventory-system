"""应收核销：只读预演、执行与回退。"""
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import dispatch
from commands.receivable_reconciliation_commands import (
    ApplyReceiptReconciliation, RevertReceiptReconciliation,
)
from database import get_db
from errors import BusinessError, ErrorCode
from services.finance_reads import existing_ledger_id as get_existing_ledger_id
from schemas.receivable_reconciliation import (
    ReceivableReconciliationApply, ReceivableReconciliationRevert,
)
from services.receivable_reconciliation_plan import build_receipt_reconciliation_plan
from uow import unit_of_work

router = APIRouter()


@router.get("/plan")
def get_reconciliation_plan(
    as_of: date = Query(..., description="截止日期 YYYY-MM-DD"),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """只读预演，返回逐笔建议与方案哈希。"""
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "账本未初始化，不能生成核销预演"},
        )
    return build_receipt_reconciliation_plan(db, ledger_id, as_of=as_of).to_dict()


@router.post("/apply")
def apply_reconciliation(
    data: ReceivableReconciliationApply,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """执行已逐笔确认的核销方案；重复执行不重复核销。"""
    confirmations = [item.model_dump(mode="json") for item in data.confirmations]
    with unit_of_work(db):
        return dispatch(ApplyReceiptReconciliation(
            account_id=account_id,
            operator=operator,
            as_of=data.as_of,
            expected_plan_hash=data.plan_hash,
            confirmations=confirmations,
        ), db)


@router.post("/revert")
def revert_reconciliation(
    data: ReceivableReconciliationRevert,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """按核销记录 ID 定向回退；只删核销记录并恢复剩余额。"""
    with unit_of_work(db):
        return dispatch(RevertReceiptReconciliation(
            account_id=account_id,
            operator=operator,
            record_ids=data.record_ids,
            reason=data.reason,
            plan_hash=data.plan_hash or "",
        ), db)
