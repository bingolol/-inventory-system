"""Personal repayment read facts and bank-source admission, without command orchestration.

The active allocation rows remain the only source for derived settlement totals;
a direct bank account and existing bank-flow claim retain their current authority.
"""
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

import models
from services.bank_account_source import require_bank_account
from enums import PersonalAdvanceStatus, RepaymentAllocationStatus, TransactionType
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.bank_source import (
    active_repayment, get_bank_transaction, require_bank_source_status, reject_linked,
)
from utils import _d, Q2
from utils.price import ROUND_HALF_UP


def active_allocated_for_advance(db: Session, account_id: int, advance_id: int) -> Decimal:
    """该垫付单从分配明细累计到的活跃已分配金额（paid_amount_l4 的派生真相源）"""
    value = db.query(
        sqlfunc.coalesce(sqlfunc.sum(models.PersonalAdvanceRepaymentAllocation.amount_l1), 0)
    ).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).scalar()
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def validate_direct_repayment_amount(db: Session, advance, requested_amount: Decimal) -> Decimal:
    """Verify remaining debt from actual allocation rows in preview and locked execution."""
    repay_amount = _d(requested_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    total = advance.amount
    allocated = active_allocated_for_advance(db, advance.account_id, advance.id)
    if allocated < 0 or allocated > total:
        raise BusinessError(
            code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"details": f"垫付单 {advance.advance_no} 实际已分配金额 {allocated} "
                             f"超出有效范围（0 至 {total}），请核对原偿还及分配明细。"},
        )
    remaining = total - allocated
    if repay_amount > remaining:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"偿还金额 {repay_amount} 超过未还余额 {remaining}。"
                f"垫付单 {advance.advance_no} 总额 {advance.amount}，已还 {allocated}。"},
            ai_instruction=(
                f"STOP_RETRYING. 垫付单 #{advance.id} 最大可偿还金额为 {remaining}，"
                "请减少偿还金额。"
            ),
        )
    if repay_amount <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "偿还金额必须大于 0"},
        )
    return repay_amount


def repayment_allocated_total(db: Session, account_id: int, repayment_id: int) -> Decimal:
    """该偿还记录已分配到各垫付单的活跃金额合计"""
    value = db.query(
        sqlfunc.coalesce(sqlfunc.sum(models.PersonalAdvanceRepaymentAllocation.amount_l1), 0)
    ).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).scalar()
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def repayment_unallocated_total(db: Session, repayment) -> Decimal:
    """单笔偿还的剩余待分配额 = 偿还金额 − 活跃分配合计（差额只显式存在，不调平）"""
    allocated = repayment_allocated_total(db, repayment.account_id, repayment.id)
    return (_d(repayment.amount_l1) - allocated).quantize(Q2, rounding=ROUND_HALF_UP)


def advance_repayment_status(amount: Decimal, paid: Decimal) -> str:
    """根据 amount 和 paid_amount 计算还款状态"""
    amount = _d(amount)
    paid = _d(paid)
    if paid <= 0:
        return PersonalAdvanceStatus.UNPAID
    if paid >= amount:
        return PersonalAdvanceStatus.PAID
    return PersonalAdvanceStatus.PARTIAL


def repayment_recipient_warnings(advance_id: Optional[int], is_reversed: bool) -> list[str]:
    """An unanchored original repayment has no structured payee/agency proof.

    Allocation completion is not identity evidence. This advisory is never an
    admission check, including when the user has already allocated every cent.
    """
    if advance_id is None and not is_reversed:
        return ["待分配偿还的实际收款人及代收授权尚未经系统核验。"
                "请人工核对银行回单、实际收款人和相关垫付单；此提示不限制分配。"]
    return []


def repayment_allocation_status(unallocated: Decimal) -> str:
    """Derive the same allocation status from the actual remaining amount."""
    return (RepaymentAllocationStatus.ALLOCATED
            if unallocated <= 0 else RepaymentAllocationStatus.PENDING)


def require_repayment_bank(db: Any, account_id: int, bank_account_id: Optional[int]):
    """新偿还只用已知银行；历史回查和既有流水分配不走这个入口。"""
    if type(bank_account_id) is not int or bank_account_id <= 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "手工现金未开放，未指定出款银行，本次未记账。"
                             "如果实际由银行出款，只确认本账本的实际出款账户；不要把现金改记银行。"},
            ai_instruction="STOP_RETRYING. 先核对实际资金来源；现金或不明先停，不默认账户、不重复提交。",
        )
    try:
        return require_bank_account(db, account_id, bank_account_id)
    except BusinessError as error:
        if error.code != ErrorCode.BANK_ACCOUNT_NOT_FOUND:
            raise
        raise BusinessError(
            code=error.code,
            data={"bank_account_id": bank_account_id,
                  "details": "指定银行在本账本找不到，本次未记账。"},
            ai_instruction="STOP_RETRYING. 先核对本账本的真实出款银行；不要默认首户或改记现金。",
        ) from error


def resolve_unallocated_bank_source(db, account_id, tx_id):
    tx = get_bank_transaction(db, account_id, tx_id, lock=True)
    if tx is None:
        raise BusinessError(code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
                            data={"bank_transaction_id": tx_id})
    existing = active_repayment(db, tx)
    if existing is not None and existing.advance_id is None:
        authority = require_bank_source_status(db, tx, {"unallocated_repayment"})
        if {"entity_type": EntityType.PERSONAL_ADVANCE_REPAYMENT.value, "entity_id": existing.id} not in authority["source_refs"]:
            reject_linked(tx)
        return tx, existing
    require_bank_source_status(db, tx, {"unclaimed"})
    if tx.transaction_type != TransactionType.OUTFLOW:
        raise BusinessError(code=ErrorCode.BANK_TRANSACTION_NOT_OUTFLOW,
                            data={"bank_transaction_id": tx_id})
    return tx, None
