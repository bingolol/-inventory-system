"""其他应付款/个人垫付 — 查询与统计 CRUD

写操作（create/repay/reverse）保留在 routers/personal_advances.py 内编排，
因为偿还流程需要 post_journal + BankTransaction + 状态更新三件事原子完成，
与 expenses/payments 现有模式一致。
本模块只负责读取查询与汇总报表。
"""

from datetime import datetime
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import func as sqlfunc, and_
import models
import schemas

from accounting_engine import _d
from services.personal_advance_link import get_linked_advance, linked_advances_by_payment_ids
from utils import Q2, get_or_404
from utils.price import ROUND_HALF_UP
from utils.sequencer import next_advance_no

# 保持对外兼容的别名
generate_advance_no = next_advance_no


def list_personal_advances(
    db: Session,
    account_id: int,
    skip: int = 0,
    limit: int = 100,
    advancer_name: str = None,
    status: str = None,
    start_date: str = None,
    end_date: str = None,
):
    """列出垫付单（含分页与过滤），返回 (total, items)"""
    q = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.account_id == account_id
    )
    if advancer_name:
        q = q.filter(models.PersonalAdvance.advancer_name.like(f"%{advancer_name}%"))
    if status:
        q = q.filter(models.PersonalAdvance.repayment_status == status)
    if start_date:
        q = q.filter(models.PersonalAdvance.advance_date_l1 >= start_date)
    if end_date:
        q = q.filter(models.PersonalAdvance.advance_date_l1 <= end_date)
    # 已冲红单据默认仍然展示（便于审计追溯），由前端标识
    total = q.count()
    items = q.order_by(models.PersonalAdvance.advance_date_l1.desc()).offset(skip).limit(limit).all()
    return total, items


def get_personal_advance(db: Session, account_id: int, advance_id: int):
    """获取单笔垫付单（含多租户过滤），不存在则抛 BusinessError"""
    return get_or_404(db, models.PersonalAdvance, advance_id, account_id)


def list_repayments_by_advance(db: Session, account_id: int, advance_id: int):
    """列出某张垫付单获得分配的全部偿还记录（按时间正序）。

    归属真相源是分配明细（#305）：只取有活跃分配行（未回滚）的偿还记录，
    不再按 PersonalAdvanceRepayment.advance_id 判归属。
    """
    return db.query(models.PersonalAdvanceRepayment).join(
        models.PersonalAdvanceRepaymentAllocation,
        models.PersonalAdvanceRepaymentAllocation.repayment_id == models.PersonalAdvanceRepayment.id,
    ).filter(
        models.PersonalAdvanceRepayment.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).order_by(models.PersonalAdvanceRepayment.repayment_date_l1.asc()).all()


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


def list_allocations_by_repayment(db: Session, account_id: int, repayment_id: int):
    """列出某笔偿还的分配明细（含已回滚行，供审计追溯），按创建顺序"""
    return db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.account_id == account_id,
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
    ).order_by(models.PersonalAdvanceRepaymentAllocation.id.asc()).all()


def get_repayment(db: Session, account_id: int, repayment_id: int):
    """获取单笔偿还记录，不存在则抛 BusinessError"""
    return get_or_404(db, models.PersonalAdvanceRepayment, repayment_id, account_id)


def get_personal_advance_summary(db: Session, account_id: int):
    """按垫付人聚合的汇总报表

    只统计未冲红的垫付单（is_reversed=False）。
    返回每位的：垫付笔数、累计金额、已还金额、未还余额。
    """
    rows = db.query(
        models.PersonalAdvance.advancer_name.label("advancer_name"),
        sqlfunc.count(models.PersonalAdvance.id).label("advance_count"),
        # 垫付金额两列互斥（DB CHECK 担保），取非空那一列求和
        sqlfunc.coalesce(sqlfunc.sum(sqlfunc.coalesce(
            models.PersonalAdvance.amount_l1, models.PersonalAdvance.amount_l2)), 0).label("total_amount"),
        sqlfunc.coalesce(sqlfunc.sum(models.PersonalAdvance.paid_amount_l4), 0).label("paid_amount"),
    ).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.is_reversed == False,
    ).group_by(models.PersonalAdvance.advancer_name).all()

    result = []
    for r in rows:
        total = _d(r.total_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        paid = _d(r.paid_amount).quantize(Q2, rounding=ROUND_HALF_UP)
        # NOTE: SQL 层 coalesce 确保不返回 None，垫付金额两列至少一列非空、paid_amount_l4 不可为 NULL
        result.append(schemas.PersonalAdvanceSummary(
            advancer_name=r.advancer_name,
            advance_count=int(r.advance_count or 0),
            total_amount=total,
            paid_amount=paid,
            remaining_amount=(total - paid).quantize(Q2, rounding=ROUND_HALF_UP),
        ))
    return result


def list_unallocated_repayments(db: Session, account_id: int):
    """列出有剩余待分配额的偿还记录（未冲红），按偿还日期正序。

    待分配的判据是「活跃分配合计 < 偿还金额」（#305 分配明细为归属真相源）：
    部分分配的偿还记录仍在此列，随分配推进递减，分完即出列。
    """
    repayments = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.account_id == account_id,
        models.PersonalAdvanceRepayment.is_reversed == False,
    ).order_by(models.PersonalAdvanceRepayment.repayment_date_l1.asc()).all()
    return [row for row in repayments if repayment_unallocated_total(db, row) > 0]


def get_pending_repayment_total(db: Session, account_id: int) -> Decimal:
    """待分配偿还款合计：各未冲红偿还记录的剩余待分配额之和。

    逐笔取「偿还金额 − 活跃分配合计」，不由「台账未还 − 2241 总账余额」的差额
    反推——差额可能还含其他成因，反推会把它们一并算成待分配偿还。
    """
    repayments = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.account_id == account_id,
        models.PersonalAdvanceRepayment.is_reversed == False,
    ).all()
    total = sum(
        (repayment_unallocated_total(db, row) for row in repayments),
        Decimal("0"),
    )
    return total.quantize(Q2, rounding=ROUND_HALF_UP)


def get_personal_advance_totals(db: Session, account_id: int):
    """汇总：未冲红垫付的总金额、已还金额、未还余额，以及待分配偿还款。

    台账未还余额只按垫付单自身的已还金额算，待分配偿还不推进台账；
    remaining_after_pending 是显式扣除待分配后的净额，两者差额不自动调平。
    """
    row = db.query(
        # 垫付金额两列互斥（DB CHECK 担保），取非空那一列求和
        sqlfunc.coalesce(sqlfunc.sum(sqlfunc.coalesce(
            models.PersonalAdvance.amount_l1, models.PersonalAdvance.amount_l2)), 0).label("total_amount"),
        sqlfunc.coalesce(sqlfunc.sum(models.PersonalAdvance.paid_amount_l4), 0).label("paid_amount"),
    ).filter(
        models.PersonalAdvance.account_id == account_id,
        models.PersonalAdvance.is_reversed == False,
    ).first()

    total = _d(row.total_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    paid = _d(row.paid_amount).quantize(Q2, rounding=ROUND_HALF_UP)
    # NOTE: SQL 层 coalesce 确保不返回 None，垫付金额两列至少一列非空、paid_amount_l4 不可为 NULL
    remaining = (total - paid).quantize(Q2, rounding=ROUND_HALF_UP)
    pending = get_pending_repayment_total(db, account_id)
    return {
        "total_amount": total,
        "paid_amount": paid,
        "remaining_amount": remaining,
        "pending_repayment_amount": pending,
        "remaining_after_pending": (remaining - pending).quantize(Q2, rounding=ROUND_HALF_UP),
    }
