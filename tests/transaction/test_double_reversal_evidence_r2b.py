"""B-3（R2c 修复后钉子）：一次 items=[] 作废恰好写一条 purchase_order_reversal 流水

update_purchase_items 的整单作废形态（items=[]）走 canonical 取消路径，
冲销统一由 purchase_order.cancelled 事件驱动；orchestrator 直连 reverse 只保留
在部分明细更新（删部分行）的冲红-重建路线。一次作废在库存侧恰好一条反向
流水、凭证侧恰好一张冲红凭证，池只被冲一次。已发生业务的单据不做硬删除。
"""
import json
import os
import pytest
from datetime import datetime
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from commands.base import dispatch
from commands.orders import CreateOrder, UpdateOrderItems
from models import Inventory, PurchaseOrder, StockMove
from models_finance import AccountMove
from tests.factories import make_product, make_supplier


def _make_purchase(db, items, supplier_id):
    return dispatch(CreateOrder(
        order_type="purchase", account_id=1, operator="test",
        items=items, supplier_id=supplier_id,
        business_date=datetime(2026, 6, 18, 10, 0, 0),
        auto_generated_from="INV-FIXTURE",
        inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _pool(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()


def test_items_empty_delete_writes_single_reversal_move(db):
    """items=[] 作废已过账采购单：单据保留为 cancelled，库存反向流水恰好一条，池只被冲一次"""
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
    supplier = make_supplier(db, 1)
    purchase_a = _make_purchase(db, [
        {"product_id": product.id, "quantity_l1": 5, "unit_price_l1": 10, "tax_rate_l1": 0},
    ], supplier.id)
    _make_purchase(db, [
        {"product_id": product.id, "quantity_l1": 10, "unit_price_l1": 10, "tax_rate_l1": 0},
    ], supplier.id)
    db.flush()
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (15, 150.00), \
        f"造数后池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    result = dispatch(UpdateOrderItems(
        order_type="purchase", account_id=1, operator="test",
        order_id=purchase_a.id, items=[],
    ), db)
    db.flush()
    assert result is None, "items=[] 语义是整单作废"
    kept = db.query(PurchaseOrder).filter(
        PurchaseOrder.id == purchase_a.id).first()
    assert kept is not None, "已发生业务的采购单禁止硬删除，应保留并作废"
    assert kept.status == "cancelled"

    # 一次作废恰好一条反向流水（冲销由 purchase_order.cancelled 事件统一驱动）
    reversals = db.query(StockMove).filter(
        StockMove.source_type == "purchase_order_reversal",
        StockMove.source_id == purchase_a.id,
    ).order_by(StockMove.id).all()
    timeline = [{
        "id": m.id,
        "source_type": m.source_type,
        "source_id": m.source_id,
        "ref_source_id": m.ref_source_id,
        "quantity_l1": str(m.quantity_l1),
        "total_cost_l2": str(m.total_cost_l2),
        "created_at": str(m.created_at),
    } for m in reversals]
    # 真实输出落盘（.scratch 不进仓库）
    out_dir = os.path.join(os.path.dirname(__file__), "..", "..", ".scratch", "r2b")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "b3_single_reversal_moves.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"deleted_order_id": purchase_a.id, "moves": timeline},
                  fh, ensure_ascii=False, indent=2)

    assert len(reversals) == 1, (
        f"一次 items=[] 删除必须恰好一条反向流水: "
        f"实际 {len(reversals)} 条，时间序 {json.dumps(timeline, ensure_ascii=False)}")
    # 凭证侧同样恰好一张冲红凭证
    reversal_moves = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == purchase_a.id,
        AccountMove.is_reversal == True,
    ).all()
    assert len(reversal_moves) == 1, \
        f"凭证侧冲红应恰好一张: 实际 {len(reversal_moves)} 张"
    # 池只被冲一次：15 → 10 件 / 150 → 100 元
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (10, 100.00), \
        f"单次冲红后的池终值变化了，请核对本钉子: qty={pool.quantity_l4} value={pool.total_value_l4}"
