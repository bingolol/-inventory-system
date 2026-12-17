# ⚠️ 注意：本路由当前仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE）：单命令走 dispatch（自带事务），复合写入用 write_transaction 包裹。
# 对账计算逻辑已下沉至 crud/reconciliations.py。

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from database import get_db
from account_dep import get_account_id
from crud.reconciliations import (
    list_partner_reconciliations,
    get_reconciliation_detail,
)

router = APIRouter()


@router.get("")
def get_all_reconciliations(
    party_type: str = Query(..., pattern="^(supplier|customer)$"),
    start_date: str = Query(...),
    end_date: str = Query(...),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """一键获取所有合作伙伴的对账汇总数据"""
    return list_partner_reconciliations(db, account_id, party_type, start_date, end_date)


@router.get("/detail")
def get_partner_reconciliation_detail(
    party_type: str = Query(..., pattern="^(supplier|customer)$"),
    partner_id: int = Query(..., gt=0),
    start_date: str = Query(...),
    end_date: str = Query(...),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db)
):
    """获取单个合作伙伴的对账明细"""
    return get_reconciliation_detail(db, account_id, party_type, partner_id, start_date, end_date)


@router.get("/period")
def get_partner_direct_bank_period(
    party_type: str = Query(..., pattern="^(supplier|customer)$"),
    partner_id: int = Query(..., gt=0),
    start_date: str = Query(...),
    end_date: str = Query(...),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    from crud.reconciliation_period import get_direct_bank_period

    return get_direct_bank_period(db, account_id, party_type, partner_id, start_date, end_date)
