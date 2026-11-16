"""D-9 回归：退货/冲红时原流水成本快照缺失必须显式报错

原先 `commands/orders/_sale.py` 与 `_cascade.py` 在原 StockMove 缺失或
`unit_cost_l2` 未锁定时静默按 `Decimal("0")` 冲回成本：收入按比例冲了、成本没冲，
利润虚增且不报错。

关键前提（决定了守卫的判定条件）：`StockMove.unit_cost_l2` 的列默认值是
`Decimal('0')`，ORM 写入时传 None 也会落成 0，所以真实故障形态是**值为 0**而不是
None。引擎 `InventoryEngine.outbound()` 写流水时同时锁定
`unit_cost_l2 = average_cost_l4`、`total_cost_l2 = qty × unit_cost`，因此
「unit_cost_l2 为 0 而 total_cost_l2 非 0」只可能来自手工、迁移或损坏数据；
而两者同为 0 是合法的真零成本（赠品）场景，不能报错。

ADR D-9 同时禁止回退 `Inventory.average_cost_l4`（期间新采购/新销售会产生
无会计意义的退货差异并污染利润表）。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from commands.orders._sale import return_sale_order
from errors import BusinessError

RETURN_ITEMS = [{"product_id": 10, "quantity": 2}]
GUARD_KEYWORD = "未锁定"


def _seed(db, unit_cost, total_cost=Decimal("500"), with_move=True):
    """已完成销售单 + 出库流水。unit_cost=None 会被列默认值落成 0"""
    db.add(models.Account(id=1, name="测试账本", type="company", code="test",
                          taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
    db.add(models.TaxpayerTypeHistory(
        account_id=1, taxpayer_type_l3="small_scale",
        effective_period="2026-06", effective_date=date(2026, 6, 1),
        basis="测试基线", confirmation_status="confirmed",
        confirmed_at=datetime(2026, 6, 1), is_initial=True))
    db.add(models.Product(id=10, account_id=1, name="测试商品", sku="T1",
                          track_inventory_l3=True))
    db.add(models.SaleOrder(id=100, account_id=1, order_no="XS-001",
                            total_price_l1=Decimal("1000"), tax_amount_l1=Decimal("0"),
                            payment_status="unpaid", status="completed",
                            sale_date_l1=datetime(2026, 6, 15), order_type='retail'))
    db.add(models.SaleItem(id=1, order_id=100, product_id=10, quantity_l1=5,
                           unit_price_l1=Decimal("200"), tax_rate_l1=Decimal("0"),
                           total_price_l1=Decimal("1000"), unit_cost_l2=unit_cost))
    if with_move:
        db.add(models.StockMove(id=1, account_id=1, product_id=10,
                                quantity_l1=Decimal("-5"),
                                unit_cost_l2=unit_cost, total_cost_l2=total_cost,
                                source_type="sale_order", source_id=100,
                                move_date_l1=datetime(2026, 6, 15)))
        # 有流水必有 Inventory 缓存行（追踪商品的不变式，reverse 的 P-8 守卫按此判定）；
        # AS-03 口径：账面价值 = Σ(方向 × total_cost)，纯出库夹具为 -total_cost
        db.add(models.Inventory(account_id=1, product_id=10, quantity_l4=-5,
                                average_cost_l4=Decimal("0"),
                                total_value_l4=-total_cost))
    db.flush()


def _call_return(db):
    return return_sale_order(db, 1, "tester", 100, "2026-06-20", "客户退货",
                             RETURN_ITEMS)


def test_成本快照不一致时显式报错而不是按零冲回(db):
    """unit_cost_l2 被列默认值落成 0，但 total_cost_l2 为 500 → 锁定失败，必须报错"""
    _seed(db, unit_cost=None)
    with pytest.raises(BusinessError) as exc:
        _call_return(db)
    details = str(exc.value.data.get("details", ""))
    assert GUARD_KEYWORD in details, f"应报成本未锁定，实际：{details}"


def test_原流水完全缺失时报错(db):
    _seed(db, unit_cost=Decimal("100"), with_move=False)
    with pytest.raises(BusinessError) as exc:
        _call_return(db)
    details = str(exc.value.data.get("details", ""))
    assert "找不到原销售出库流水" in details, f"实际：{details}"


def test_报错前不写入反向流水(db):
    """守卫必须在 InventoryEngine.reverse() 之前触发，否则报错时留下部分写入"""
    _seed(db, unit_cost=None)
    with pytest.raises(BusinessError):
        _call_return(db)
    written = db.query(models.StockMove).filter(
        models.StockMove.source_type == "sale_order_reversal").count()
    assert written == 0, "守卫应在 reverse() 之前触发，不留部分写入"


def test_成本已锁定时不触发守卫(db):
    """反向判据：成本已锁定（unit_cost=100，total_cost=500）时退货必须正常走完。

    原写法把断言写在 except 里，正常路径一条断言都不执行；这里正向断言退货成功。
    """
    _seed(db, unit_cost=Decimal("100"), total_cost=Decimal("500"))
    result = _call_return(db)  # 不抛即通过；抛出会带着真实 details 失败
    assert result is not None, "退货应返回结果"
    reversal = db.query(models.StockMove).filter(
        models.StockMove.source_type == "sale_order_reversal").all()
    assert reversal, "成本已锁定时应真的写出反向流水"


def test_真零成本赠品不触发守卫(db):
    """反向判据：unit_cost 与 total_cost 同为 0 是合法场景（赠品），不能当成锁定失败。"""
    _seed(db, unit_cost=Decimal("0"), total_cost=Decimal("0"))
    result = _call_return(db)  # 不抛即通过
    assert result is not None, "赠品退货应返回结果"
    reversal = db.query(models.StockMove).filter(
        models.StockMove.source_type == "sale_order_reversal").all()
    assert reversal, "真零成本退货应真的写出反向流水"
