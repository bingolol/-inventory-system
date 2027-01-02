"""P-8：InventoryEngine.reverse 缓存行缺失不得静默返回

原实现冲红流水写入后查 Inventory 缓存行，`if not inv: return` 静默返回——
冲红 StockMove 已进会话、缓存不更新、AS-03 一致性校验被跳过，库存明细与
总账从此背离。修复后缓存行缺失抛 INVENTORY_CACHE_ROW_MISSING，
调用方按事务边界整体回滚，不留半截冲红。

前置事实（实读 engine_inventory.py）：正常序列里 reverse 之前必有缓存行——
inbound 对追踪商品总是创建 Inventory 行（缺则建）；不追踪库存商品在
track_inventory 早退分支直接返回，不走到缓存检查。因此缓存行缺失只出现在
数据被外力破坏的不一致状态，显式拒绝而不是继续写。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from errors import BusinessError, ErrorCode
from engine_inventory import InventoryEngine
from tests.factories import ensure_default_account, make_product

ACCOUNT_ID = 1


@pytest.fixture
def seeded(db):
    ensure_default_account(db, account_id=ACCOUNT_ID, name="冲红缓存守卫", code="rev-guard")
    product = make_product(db, ACCOUNT_ID, purchase_price=Decimal("10"))
    db.commit()
    return db, product.id


def _inbound(db, pid, source_id=1):
    InventoryEngine(db).inbound(
        operator="fixture-stock", account_id=ACCOUNT_ID, product_id=pid, quantity=5,
        unit_price=Decimal("10"), source_type="purchase_order", source_id=source_id,
        move_date=datetime(2026, 6, 1),
    )


def test_reverse_without_cache_row_raises(seeded):
    """缓存行缺失时 reverse 必须拒绝，而不是静默写半截冲红"""
    db, pid = seeded
    _inbound(db, pid)
    db.commit()

    # 制造数据不一致：正常序列 inbound 必建缓存行，这里删除模拟缓存丢失
    inv = db.query(models.Inventory).filter(models.Inventory.product_id == pid).one()
    db.delete(inv)
    db.flush()

    with pytest.raises(BusinessError) as exc:
        InventoryEngine(db).reverse(
            operator="fixture-stock", account_id=ACCOUNT_ID, product_id=pid, quantity=5,
            unit_cost=Decimal("0"), source_type="purchase_order", source_id=1,
            move_date=datetime(2026, 6, 20),
        )
    assert exc.value.code == ErrorCode.INVENTORY_CACHE_ROW_MISSING, exc.value.data

    # 半截冲红不入库：调用方按事务边界回滚后无冲红流水残留
    db.rollback()
    assert db.query(models.StockMove).filter(
        models.StockMove.source_type == "purchase_order_reversal",
        models.StockMove.source_id == 1,
    ).count() == 0


def test_reverse_with_cache_row_normal_path_unchanged(seeded):
    """缓存行在时冲红照常：守卫不堵正常路径"""
    db, pid = seeded
    _inbound(db, pid)
    db.commit()

    InventoryEngine(db).reverse(
        operator="fixture-stock", account_id=ACCOUNT_ID, product_id=pid, quantity=5,
        unit_cost=Decimal("0"), source_type="purchase_order", source_id=1,
        move_date=datetime(2026, 6, 20),
    )
    db.commit()

    inv = db.query(models.Inventory).filter(models.Inventory.product_id == pid).one()
    assert inv.quantity_l4 == 0
    assert Decimal(str(inv.total_value_l4)) == 0.0
    assert db.query(models.StockMove).filter(
        models.StockMove.source_type == "purchase_order_reversal",
        models.StockMove.source_id == 1,
    ).count() == 1
