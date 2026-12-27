"""按当前账本查询产品采购分类和库存数量，不作业务准入判断。"""
from __future__ import annotations

from decimal import Decimal
from sqlalchemy import func
from sqlalchemy.orm import Session
from enums import OrderStatus
from models import PurchaseOrder, PurchaseItem, StockMove


def inventory_classification_state(db: Session, account_id: int, product_ids: list[int]) -> tuple[dict[int, list[str | None]], dict[int, Decimal]]:
    """查询采购分类与带正负方向的库存流水合计，缓存不参与准入。"""
    rows = db.query(PurchaseItem.product_id, PurchaseOrder.inventory_account_code_l3).join(PurchaseOrder).filter(
        PurchaseOrder.account_id == account_id, PurchaseOrder.status == OrderStatus.COMPLETED,
        PurchaseItem.product_id.in_(product_ids)).all()
    codes = {product_id: [] for product_id in product_ids}
    for product_id, code in rows:
        codes[product_id].append(code)
    quantities = dict(db.query(StockMove.product_id, func.sum(StockMove.quantity_l1)).filter(
        StockMove.account_id == account_id, StockMove.product_id.in_(product_ids)
    ).group_by(StockMove.product_id).all())
    return codes, quantities
