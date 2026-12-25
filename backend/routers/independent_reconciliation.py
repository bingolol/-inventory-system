"""跨单据独立核对只读接口。"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from lineage import reads
from models import BankAccount, Inventory
from services.independent_reconciliation import reconcile

router = APIRouter()


@router.get("/independent-reconciliation")
@reads(Inventory.quantity_l4)
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(BankAccount.balance_l4)
def independent_reconciliation(
    as_of: Optional[date] = Query(default=None, description="截止日期 YYYY-MM-DD；不传按当前全量核对"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """跨单据独立核对（只读）。

    出口层读取库存明细与银行账户的 L4 缓存快照后交给服务层，服务层不直接读 L4 列。
    按截止日期核对时缓存是当前值，不参与历史口径比较。
    """
    inventory_snapshot = None
    bank_balance_snapshot = None
    if as_of is None:
        inv_rows = db.query(Inventory).filter(Inventory.account_id == account_id).all()
        inventory_snapshot = {
            row.product_id: {
                "quantity": row.quantity_l4,
                "average_cost": row.average_cost_l4,
                "total_value": row.total_value_l4,
            }
            for row in inv_rows
        }
        bank_rows = db.query(BankAccount).filter(BankAccount.account_id == account_id).all()
        bank_balance_snapshot = {row.id: row.balance_l4 for row in bank_rows}
    return reconcile(
        db, account_id, as_of=as_of,
        inventory_snapshot=inventory_snapshot,
        bank_balance_snapshot=bank_balance_snapshot,
    )
