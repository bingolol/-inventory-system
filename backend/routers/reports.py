# ⚠️ 注意：本路由当前仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE）：单命令走 dispatch（自带事务），复合写入用 write_transaction 包裹。

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from decimal import Decimal
from database import get_db
from account_dep import get_account_id
import schemas, crud
from utils import _d, Q2
from utils.price import ROUND_HALF_UP

router = APIRouter()


@router.get("/overview", response_model=schemas.ReportOverview)
def get_overview(account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return crud.get_overview(db, account_id)


@router.get("/purchase")
def get_purchase_report(start_date: str = None, end_date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    orders = crud.get_purchase_report(db, account_id, start_date, end_date)
    result = []
    for o in orders:
        items = []
        for item in o.items:
            items.append({
                "id": item.id, "product_id": item.product_id,
                "product_name": item.product.name if item.product else None,
                "quantity": item.quantity_l1, "unit_price": item.unit_price_l1,
                "total_price": item.total_price_l1
            })
        result.append({
            "id": o.id, "order_no": o.order_no,
            "supplier_name": o.supplier.name if o.supplier else None,
            "total_price": o.total_price_l1, "status": o.status,
            "purchase_date": o.purchase_date_l1.isoformat() if o.purchase_date_l1 else None,
            "notes": o.notes, "items": items
        })
    total = sum((_d(o.total_price_l1) for o in orders), Decimal('0'))
    return {"total_amount": total.quantize(Q2, rounding=ROUND_HALF_UP), "count": len(orders), "items": result}


@router.get("/sale")
def get_sale_report(start_date: str = None, end_date: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    orders = crud.get_sale_report(db, account_id, start_date, end_date)
    result = []
    for o in orders:
        items = []
        for item in o.items:
            items.append({
                "id": item.id, "product_id": item.product_id,
                "product_name": item.product.name if item.product else None,
                "quantity": item.quantity_l1, "unit_price": item.unit_price_l1,
                "total_price": item.total_price_l1
            })
        result.append({
            "id": o.id, "order_no": o.order_no,
            "customer_name": o.customer.name if o.customer else "散客",
            "total_price": o.total_price_l1, "status": o.status,
            "sale_date": o.sale_date_l1.isoformat() if o.sale_date_l1 else None,
            "notes": o.notes, "items": items
        })
    total = sum((_d(o.total_price_l1) for o in orders), Decimal('0'))
    return {"total_amount": total.quantize(Q2, rounding=ROUND_HALF_UP), "count": len(orders), "items": result}


@router.get("/trend")
def get_trend(days: int = 7, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return crud.get_trend(db, account_id, days)


