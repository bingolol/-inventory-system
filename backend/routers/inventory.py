from typing import Dict, List

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from database import get_db
from account_dep import get_account_id, get_operator
from dependencies import Pagination
from schemas import PaginatedResponse
from schemas.inventory_adjustment import InventoryAdjustmentReadOut
from schemas.action_receipts import InventoryApprovalOut, InventoryReversalOut
import schemas, crud
from commands import dispatch, AdjustInventory, ApproveInventoryAdjustment
from errors import BusinessError, ErrorCode
from lineage import reads
from models import Inventory, Product

router = APIRouter()


def _inventory_caches(db: Session, account_id: int, product_ids: List[int]) -> Dict[int, Inventory]:
    if not product_ids:
        return {}
    rows = db.query(Inventory).filter(
        Inventory.account_id == account_id,
        Inventory.product_id.in_(product_ids),
    ).all()
    return {row.product_id: row for row in rows}


@router.get("")
# Inventory 两个 L4 是成本引擎算好的展示值：出口层只装配进响应不参与计算（§2.12，
# 作域分层见 lineage.SCOPES）；last_updated 无 _l1~_l4 后缀，不属真相源体系，无法声明
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(Product.min_stock_l3)
@reads(Product.purchase_price_l3)
@reads(Product.sale_price_l3)
def list_inventory(pag: Pagination = Depends(), alert_only: bool = False, search: str = None, category: str = None, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    total, items = crud.list_inventory(db, account_id, skip=pag.skip, limit=pag.limit, alert_only=alert_only, search=search, category=category)
    caches = _inventory_caches(db, account_id, [p.id for p, _ in items if p])
    result = []
    for p, current_qty in items:
        cache = caches.get(p.id) if p else None
        result.append(schemas.InventoryOut(
            id=0, product_id=p.id, quantity=current_qty,
            average_cost=cache.average_cost_l4 if cache else None,
            total_value=cache.total_value_l4 if cache else None,
            product_name=p.name if p else "",
            product_sku=p.sku if p else "",
            product_category=p.category if p else "",
            product_unit=p.unit if p else "",
            min_stock=p.min_stock_l3 if p else 0,
            purchase_price=p.purchase_price_l3 if p else 0,
            sale_price=p.sale_price_l3 if p else 0,
            last_updated=cache.last_updated if cache else None,
            is_alert=current_qty < (p.min_stock_l3 if p else 0)
        ))
    return PaginatedResponse(total=total, items=result)


@router.get("/alerts", response_model=List[schemas.InventoryOut])
# 同 list_inventory：商品 L3 列 + Inventory L4 展示值都要在出口层声明（§2.12）
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
@reads(Product.min_stock_l3)
@reads(Product.purchase_price_l3)
@reads(Product.sale_price_l3)
def get_alerts(account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    items = crud.get_stock_alerts(db, account_id)
    caches = _inventory_caches(db, account_id, [p.id for p, _ in items if p])
    result = []
    for p, current_qty in items:
        cache = caches.get(p.id) if p else None
        result.append(schemas.InventoryOut(
            id=0, product_id=p.id, quantity=current_qty,
            average_cost=cache.average_cost_l4 if cache else None,
            total_value=cache.total_value_l4 if cache else None,
            product_name=p.name if p else "",
            product_sku=p.sku if p else "",
            product_category=p.category if p else "",
            product_unit=p.unit if p else "",
            min_stock=p.min_stock_l3 if p else 0,
            purchase_price=p.purchase_price_l3 if p else 0,
            sale_price=p.sale_price_l3 if p else 0,
            last_updated=cache.last_updated if cache else None,
            is_alert=True
        ))
    return result


@router.put("/{product_id}", response_model=schemas.InventoryOut)
# 调整后的回执只装配引擎算好的 L4 展示值（§2.12）；调整本体在 commands → InventoryEngine
@reads(Inventory.quantity_l4)
@reads(Inventory.average_cost_l4)
@reads(Inventory.total_value_l4)
def adjust_inventory(product_id: int, data: schemas.InventoryAdjust, account_id: int = Depends(get_account_id), operator: str = Depends(get_operator), db: Session = Depends(get_db)):
    inv = dispatch(AdjustInventory(
        account_id=account_id,
        operator=operator,
        product_id=product_id,
        quantity=data.quantity,
        idempotency_key=data.idempotency_key,
        adjust_date=data.adjust_date,
        reason=data.reason,
        unit_cost=data.unit_cost,
        approved=data.approved,
        disposition=data.disposition,
        gain_account_code=data.gain_account_code,
    ), db)
    if not inv:
        raise BusinessError(code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": product_id})
    db.refresh(inv)
    p = inv.product
    return schemas.InventoryOut(
        id=inv.id, product_id=inv.product_id, quantity=inv.quantity_l4,
        average_cost=inv.average_cost_l4,
        # 库存总额的唯一真相源是成本引擎维护的 total_value_l4（= Σ 方向 × StockMove.total_cost_l2，
        # AS-03）。单价 × 数量是同一事实的第二套算法：除法保留 6 位后再乘会漂
        # （12 件 × 12.083333 = 144.999996 ≠ 账面 145.00）。
        total_value=inv.total_value_l4,
        product_name=p.name if p else "",
        product_sku=p.sku if p else "",
        product_category=p.category if p else "",
        product_unit=p.unit if p else "",
        min_stock=p.min_stock_l3 if p else 0,
        purchase_price=p.purchase_price_l3 if p else 0,
        sale_price=p.sale_price_l3 if p else 0,
        last_updated=inv.last_updated,
        is_alert=inv.quantity_l4 < (p.min_stock_l3 if p else 0),
        adjustment_id=getattr(inv, "adjustment_id", None),
        adjustment_receipt=getattr(inv,"adjustment_receipt",None),
        idempotent_replay=bool(getattr(inv,"idempotent_replay",False)),
    )


@router.post("/{product_id}/approve", response_model=InventoryApprovalOut)
def approve_inventory_adjustment(product_id: int, data: schemas.InventoryApprove,
                                 account_id: int = Depends(get_account_id),
                                 operator: str = Depends(get_operator),
                                 db: Session = Depends(get_db)):
    """审批盘点调整：将 1901 待处理财产损溢转销至损益/应收科目（#72）。"""
    return dispatch(ApproveInventoryAdjustment(
        account_id=account_id,
        operator=operator,
        product_id=product_id,
        adj_id=data.adj_id,
        disposition=data.disposition,
        approve_date=data.approve_date,
        gain_account_code=data.gain_account_code,
    ), db)


@router.get("/{product_id}/adjustments/{adj_id}", response_model=InventoryAdjustmentReadOut)
def get_inventory_adjustment(product_id:int,adj_id:int,account_id:int=Depends(get_account_id),db:Session=Depends(get_db)):
    from services.finance_reads import existing_ledger_id
    from services.inventory_adjustment_source import read_by_reference,invalid
    ledger=existing_ledger_id(db,account_id)
    if not ledger:raise invalid("当前账本永久总账归属未核")
    return read_by_reference(db,account_id,ledger,product_id,adj_id=adj_id)


@router.get("/{product_id}/adjustment-by-key")
def get_inventory_adjustment_by_key(product_id:int,idempotency_key:str,account_id:int=Depends(get_account_id),db:Session=Depends(get_db)):
    from services.finance_reads import existing_ledger_id
    from services.inventory_adjustment_source import read_by_reference,invalid
    ledger=existing_ledger_id(db,account_id)
    if not ledger:raise invalid("当前账本永久总账归属未核")
    return read_by_reference(db,account_id,ledger,product_id,idempotency_key=idempotency_key)


@router.post("/{product_id}/adjustments/{adj_id}/reverse", response_model=InventoryReversalOut)
def reverse_inventory_adjustment(product_id:int,adj_id:int,data:schemas.order.InventoryReverse,
    account_id:int=Depends(get_account_id),operator:str=Depends(get_operator),db:Session=Depends(get_db)):
    from commands.product_commands import ReverseInventoryAdjustment
    from services.finance_reads import existing_ledger_id
    from services.inventory_adjustment_source import read_by_reference
    result=dispatch(ReverseInventoryAdjustment(account_id=account_id,operator=operator,product_id=product_id,
                                                adj_id=adj_id,reason=data.reason),db)
    return {**result,**read_by_reference(db,account_id,existing_ledger_id(db,account_id),product_id,adj_id=adj_id)}
