"""B-3 取证（只取证，不修）：已过账采购单 items=[] 删除写两条反向流水

R1 报告：update_purchase_items 对已过账单 items=[] 删除时，
orchestrator reverse（_purchase.py:246，不经事件）先写一条冲红流水，
purchase_order.deleted 事件处理器的 reverse（force=True）再写一条——
同一次删除出现两条 purchase_order_reversal 流水。

实测（R2b，worktree fix/r2b-truth-source）：池充足（删除后剩余价值仍能
吸收事件侧守卫）时两条冲红流水都落库；池不足时第二条被 R1 的事件守卫
拦下并整体回滚。修复涉及 orchestrator/事件协调口径（谁负责冲红、事件侧
要不要跳过已冲红的行），另行立项；本文件只钉现状作跟进证据。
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


def test_items_empty_delete_writes_two_reversal_moves(db):
    """取证钉子：一次 items=[] 删除写两条冲红流水（不是期望口径，不改代码）"""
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
    assert (pool.quantity_l4, float(pool.total_value_l4)) == (15, 150.00), \
        f"造数后池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    result = dispatch(UpdateOrderItems(
        order_type="purchase", account_id=1, operator="test",
        order_id=purchase_a.id, items=[],
    ), db)
    db.flush()
    assert result is None, "items=[] 语义是删除整单"
    assert db.query(PurchaseOrder).filter(
        PurchaseOrder.id == purchase_a.id).first() is None

    # 钉住缺陷现状：两条 purchase_order_reversal 流水指向同一次删除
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
    with open(os.path.join(out_dir, "b3_double_reversal_moves.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"deleted_order_id": purchase_a.id, "moves": timeline},
                  fh, ensure_ascii=False, indent=2)

    assert len(reversals) == 2, (
        f"若该缺陷已修（一次删除只写一条冲红流水），请把本取证钉子改为单条断言: "
        f"实际 {len(reversals)} 条，时间序 {json.dumps(timeline, ensure_ascii=False)}")
    # 双重冲红的净效果：池被冲两次
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, float(pool.total_value_l4)) == (5, 50.00), \
        f"双重冲红后的池终值变化了，请更新本取证钉子: qty={pool.quantity_l4} value={pool.total_value_l4}"
