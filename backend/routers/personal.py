from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from decimal import Decimal
from database import get_db
from account_dep import get_account_id, get_operator
from dependencies import Pagination, DateRange
from models import PersonalTransaction
from errors import BusinessError, ErrorCode
from utils import get_or_404
from image_utils import delete_old_image
import schemas, crud
from commands import dispatch, CreatePersonalTransaction, UpdatePersonalTransaction, DeletePersonalTransaction

router = APIRouter()

# 分类合法性由命令契约的 category_in_direction 步骤判定（唯一实现），
# 路由只做 payload → Command 的构造与响应装配。


@router.get("/category_summary")
def get_category_summary(
    type: str = None, date_range: DateRange = Depends(),
    account_id: int = Depends(get_account_id), db: Session = Depends(get_db)
):
    return crud.get_personal_category_summary(
        db, account_id, type=type, start_date=date_range.start, end_date=date_range.end
    )


@router.get("/monthly_summary")
def get_monthly_summary(
    type: str = None, months: int = 12,
    account_id: int = Depends(get_account_id), db: Session = Depends(get_db)
):
    return crud.get_personal_monthly_summary(db, account_id, type=type, months=months)


@router.get("/summary")
def get_summary(account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return crud.get_personal_summary(db, account_id)


@router.get("")
def list_transactions(
    pag: Pagination = Depends(),
    type: str = None, category: str = None, date_range: DateRange = Depends(),
    account_id: int = Depends(get_account_id), db: Session = Depends(get_db)
):
    total, items, sum_income, sum_expense, sum_balance = crud.list_personal_transactions(
        db, account_id, skip=pag.skip, limit=pag.limit, type=type, category=category, start_date=date_range.start, end_date=date_range.end
    )
    return {
        "total": total,
        "items": [schemas.PersonalTransactionOut.model_validate(item) for item in items],
        "sum_income": sum_income,
        "sum_expense": sum_expense,
        "sum_balance": sum_balance,
    }


@router.post("", response_model=schemas.PersonalTransactionOut)
def create_transaction(data: schemas.PersonalTransactionCreate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    tx = dispatch(CreatePersonalTransaction(
        account_id=account_id,
        operator=operator,
        type=data.type,
        amount=data.amount,
        category=data.category,
        description=data.description,
        image_url=data.image_url or "",
        date=data.date,
    ), db)
    db.refresh(tx)
    return tx


@router.put("/{tx_id}", response_model=schemas.PersonalTransactionOut)
def update_transaction(tx_id: int, data: schemas.PersonalTransactionUpdate, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    # 分类合法性（含「未传 type 时按原行方向判定」）由命令契约的
    # category_in_direction 步骤判定，路由不再先查一次原记录再校验一遍
    tx = dispatch(UpdatePersonalTransaction(
        account_id=account_id,
        operator=operator,
        tx_id=tx_id,
        type=data.type,
        amount=data.amount,
        category=data.category,
        description=data.description,
        image_url=data.image_url,
        date=data.date,
    ), db)
    if not tx:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "个人流水记录", "order_id": tx_id})
    db.refresh(tx)
    return tx


@router.delete("/{tx_id}")
def delete_transaction(tx_id: int, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    # 先查记录获取image_url
    tx = get_or_404(db, PersonalTransaction, tx_id, account_id)
    # 删除关联图片文件
    if tx.image_url:
        delete_old_image(tx.image_url)
    if not dispatch(DeletePersonalTransaction(
        account_id=account_id,
        operator=operator,
        tx_id=tx_id,
    ), db):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "个人流水记录", "order_id": tx_id})
    return {"message": "已删除"}
