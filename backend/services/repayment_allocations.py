"""Write only repayment allocation facts and derived caches; transaction and authority belong to commands."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from lineage import writes
from operation_result import EntityType
from services.repayment_facts import (
    active_allocated_for_advance, advance_repayment_status, repayment_allocation_status,
    repayment_unallocated_total,
)
from source_ref import SourceRef
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from models import (
    PersonalAdvance,
    PersonalAdvanceRepaymentAllocation,
)


@writes(PersonalAdvance.paid_amount_l4)
def derive_advance_ledger(db: Any, advance) -> None:
    """按分配明细活跃行重算垫付单的 paid_amount_l4 与 repayment_status。

    明细归属的唯一真相源是分配明细表（#305）：已还金额=活跃分配行合计，
    台账列只是派生镜像；分配、回滚、红冲偿还后都必须走到这里。
    """
    paid = active_allocated_for_advance(db, advance.account_id, advance.id)
    advance.paid_amount_l4 = paid
    advance.repayment_status = advance_repayment_status(advance.amount, paid)



@writes(PersonalAdvanceRepaymentAllocation.amount_l1)
def create_allocation_row(db: Any, account_id: int, repayment, advance, amount: Decimal):
    """写入一条分配明细（活跃行），来源引用指向该偿还记录。调用方负责先校验。"""
    amount = _d(amount).quantize(Q2, rounding=ROUND_HALF_UP)
    ref = SourceRef.document(EntityType.PERSONAL_ADVANCE_REPAYMENT, repayment.id)
    row = PersonalAdvanceRepaymentAllocation(
        account_id=account_id,
        repayment_id=repayment.id,
        advance_id=advance.id,
        amount_l1=amount,
        source_type=ref.source_type,
        source_id=ref.source_id,
        is_reversed=False,
    )
    db.add(row)
    db.flush()
    return row



def rollback_repayment_allocations(db: Any, repayment) -> list:
    """红冲偿还/整体回滚：该偿还的全部活跃分配明细翻 is_reversed，返回受影响垫付单。

    翻位后立即 flush：会话 autoflush 关闭时，紧随其后的派生求和必须读到回滚后的
    活跃行集合，不得读到回滚前的旧值。
    """
    rows = db.query(PersonalAdvanceRepaymentAllocation).filter(
        PersonalAdvanceRepaymentAllocation.repayment_id == repayment.id,
        PersonalAdvanceRepaymentAllocation.account_id == repayment.account_id,
        PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).all()
    for row in rows:
        row.is_reversed = True
        row.reversed_at = datetime.now()
    if rows:
        db.flush()
    return rows



def sync_allocation_status(db: Any, repayment) -> None:
    """按剩余待分配额推进 allocation_status：分完转 allocated，有剩余回 pending"""
    repayment.allocation_status = repayment_allocation_status(repayment_unallocated_total(db, repayment))
    # Persist derived totals and status in this transaction before callers refresh either row.
    db.flush()



def derive_advances(db: Any, account_id: int, advance_ids) -> list:
    """对一批垫付单重算派生台账，去重并刷新后返回 ORM 对象"""
    advances = []
    for advance_id in dict.fromkeys(advance_ids):
        advance = db.query(PersonalAdvance).filter(
            PersonalAdvance.id == advance_id,
            PersonalAdvance.account_id == account_id,
        ).first()
        if advance is not None:
            derive_advance_ledger(db, advance)
            advances.append(advance)
    return advances
