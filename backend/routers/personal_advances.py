"""其他应付款/个人垫付路由

写操作全部下沉到 commands.personal_advance_commands，
router 只负责 HTTP 解析 + dispatch。

端点：
- GET    /api/personal-advances                       列表（分页+过滤）
- GET    /api/personal-advances/totals                汇总卡片
- GET    /api/personal-advances/summary               按垫付人聚合
- GET    /api/personal-advances/repayments/unallocated            待分配偿还清单
- POST   /api/personal-advances/repayments/unallocated            关联流水生成待分配偿还
- POST   /api/personal-advances/repayments/{rid}/reverse          红冲待分配偿还
- GET    /api/personal-advances/repayments/{rid}/allocations      分配明细列表（#305）
- POST   /api/personal-advances/repayments/{rid}/allocations      分配（拆多张/可部分，#305）
- POST   /api/personal-advances/repayments/{rid}/allocations/{aid}/reverse  撤销分配（#305）
- GET    /api/personal-advances/{id}                  单笔详情
- POST   /api/personal-advances                       创建垫付
- POST   /api/personal-advances/{id}/repay            偿还（支持部分偿还）
- POST   /api/personal-advances/{id}/reverse          红冲垫付单
- GET    /api/personal-advances/{id}/repayments       偿还明细列表（按分配明细归属）
- POST   /api/personal-advances/{id}/repayments/{rid}/reverse  红冲单笔偿还
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from typing import Optional

from database import get_db
from schemas import (
    PersonalAdvanceCreate, PersonalAdvanceOut,
    PersonalAdvanceRepaymentCreate, PersonalAdvanceRepaymentOut,
    PersonalAdvanceSummary, PaginatedResponse, RepaymentAllocationCreate,
    RepaymentAllocationOut, UnallocatedRepaymentCreate,
)
from account_dep import get_account_id, get_operator
from dependencies import Pagination, DateRange
from errors import BusinessError, ErrorCode
from uow import unit_of_work
import crud
from commands.base import dispatch
from commands.personal_advance_commands import (
    AllocateRepayment,
    CreatePersonalAdvance,
    CreateUnallocatedRepayment,
    RepayPersonalAdvance,
    ReversePersonalAdvance,
    ReversePersonalAdvanceRepayment,
    ReverseRepaymentAllocation,
    ReverseUnallocatedRepayment,
)

router = APIRouter()


# ── 列表与查询 ──

@router.get("", response_model=PaginatedResponse)
def list_personal_advances(
    pag: Pagination = Depends(),
    advancer_name: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    date_range: DateRange = Depends(),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """列表（分页+过滤）"""
    total, items = crud.list_personal_advances(
        db, account_id, skip=pag.skip, limit=pag.limit,
        advancer_name=advancer_name, status=status,
        start_date=date_range.start, end_date=date_range.end,
    )
    return PaginatedResponse(
        total=total,
        items=[PersonalAdvanceOut.model_validate(it).model_dump() for it in items],
    )


@router.get("/totals")
def get_totals(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """汇总卡片：总垫付、已还、未还"""
    return crud.get_personal_advance_totals(db, account_id)


@router.get("/summary", response_model=list[PersonalAdvanceSummary])
def get_summary(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """按垫付人聚合"""
    return crud.get_personal_advance_summary(db, account_id)


# ── 待分配偿还（关联已有银行流水，不新建支出）──
# 字面量路径必须先于 /{advance_id} 注册，否则会被当成垫付单ID解析

@router.get("/repayments/unallocated", response_model=list[PersonalAdvanceRepaymentOut])
def list_unallocated_repayments(
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """待分配偿还清单：已过账但尚未指定冲哪张垫付单"""
    return [
        PersonalAdvanceRepaymentOut.model_validate(it)
        for it in crud.list_unallocated_repayments(db, account_id)
    ]


@router.post("/repayments/unallocated")
def create_unallocated_repayment(
    data: UnallocatedRepaymentCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """关联已有支出流水生成待分配偿还凭证（借 2241 / 贷 1002），不新建银行支出"""
    with unit_of_work(db):
        return dispatch(CreateUnallocatedRepayment(
            account_id=account_id,
            operator=operator,
            data=data,
        ), db)


@router.post("/repayments/{repayment_id}/reverse")
def reverse_unallocated_repayment(
    repayment_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """红冲待分配偿还凭证：只冲凭证，银行流水原样保留"""
    with unit_of_work(db):
        return dispatch(ReverseUnallocatedRepayment(
            account_id=account_id,
            operator=operator,
            repayment_id=repayment_id,
        ), db)


# ── 偿还分配明细（#305）：一笔偿还拆多行分配到垫付单，每行可部分 ──

@router.get("/repayments/{repayment_id}/allocations", response_model=list[RepaymentAllocationOut])
def list_repayment_allocations(
    repayment_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """某笔偿还的分配明细（含已回滚行，供审计追溯）"""
    crud.get_repayment(db, account_id, repayment_id)  # 权限/存在性校验
    return [
        RepaymentAllocationOut.model_validate(row)
        for row in crud.list_allocations_by_repayment(db, account_id, repayment_id)
    ]


@router.post("/repayments/{repayment_id}/allocations")
def allocate_repayment(
    repayment_id: int,
    data: RepaymentAllocationCreate,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """把偿还金额拆分分配到多张垫付单（每行可部分金额）；不改总账，只改明细归属"""
    with unit_of_work(db):
        return dispatch(AllocateRepayment(
            account_id=account_id,
            operator=operator,
            repayment_id=repayment_id,
            data=data,
        ), db)


@router.post("/repayments/{repayment_id}/allocations/{allocation_id}/reverse")
def reverse_repayment_allocation(
    repayment_id: int,
    allocation_id: int,
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
    db: Session = Depends(get_db),
):
    """撤销一条分配明细：保留审计轨迹，受影响垫付单台账按明细重算"""
    with unit_of_work(db):
        return dispatch(ReverseRepaymentAllocation(
            account_id=account_id,
            operator=operator,
            repayment_id=repayment_id,
            allocation_id=allocation_id,
        ), db)


@router.get("/{advance_id}", response_model=PersonalAdvanceOut)
def get_personal_advance(
    advance_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """单笔详情"""
    advance = crud.get_personal_advance(db, account_id, advance_id)
    return PersonalAdvanceOut.model_validate(advance)


@router.get("/{advance_id}/repayments", response_model=list[PersonalAdvanceRepaymentOut])
def list_repayments(
    advance_id: int,
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """偿还明细列表"""
    crud.get_personal_advance(db, account_id, advance_id)  # 权限/存在性校验
    items = crud.list_repayments_by_advance(db, account_id, advance_id)
    return [PersonalAdvanceRepaymentOut.model_validate(it) for it in items]


# ── 创建垫付 ──

@router.post("")
def create_personal_advance(
    data: PersonalAdvanceCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """创建垫付单"""
    with unit_of_work(db):
        return dispatch(CreatePersonalAdvance(
            account_id=account_id,
            operator=operator,
            data=data,
        ), db)


# ── 偿还垫付 ──

@router.post("/{advance_id}/repay")
def repay_personal_advance(
    advance_id: int,
    data: PersonalAdvanceRepaymentCreate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """偿还垫付单（支持部分偿还）"""
    with unit_of_work(db):
        return dispatch(RepayPersonalAdvance(
            account_id=account_id,
            operator=operator,
            advance_id=advance_id,
            data=data,
        ), db)


# ── 红冲垫付单 ──

@router.post("/{advance_id}/reverse")
def reverse_personal_advance(
    advance_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """红冲垫付单"""
    with unit_of_work(db):
        return dispatch(ReversePersonalAdvance(
            account_id=account_id,
            operator=operator,
            advance_id=advance_id,
        ), db)


# ── 红冲单笔偿还 ──

@router.post("/{advance_id}/repayments/{repayment_id}/reverse")
def reverse_repayment(
    advance_id: int,
    repayment_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """红冲单笔偿还记录"""
    with unit_of_work(db):
        return dispatch(ReversePersonalAdvanceRepayment(
            account_id=account_id,
            operator=operator,
            advance_id=advance_id,
            repayment_id=repayment_id,
        ), db)
