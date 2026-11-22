# ⚠️ 注意：本路由当前仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE）：单命令走 dispatch（自带事务），复合写入用 write_transaction 包裹。

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from database import get_db
from account_dep import get_account_id
import schemas, crud

router = APIRouter()


@router.get("/overview", response_model=schemas.ReportOverview)
def get_overview(account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return crud.get_overview(db, account_id)


@router.get("/trend")
def get_trend(days: int = 7, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return crud.get_trend(db, account_id, days)
