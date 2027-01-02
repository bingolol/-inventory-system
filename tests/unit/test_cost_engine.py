"""cost_engine 单元测试 — 加权平均成本 L2 真相源（BR-7 / AS-03 护栏）

覆盖:
  1. weighted_average 纯函数边界（零/负库存、精度）
  2. straight_line_depreciation 纯函数（月折旧、满额返 0、尾差封顶）
  3. 入库→出库→再入库 序列：InventoryEngine 真实调用链下断言单价
"""
from datetime import datetime
from decimal import Decimal

import pytest

from cost_engine import weighted_average, straight_line_depreciation
from engine_inventory import InventoryEngine
from models import Inventory
from tests.factories import ensure_default_account, make_product


class TestWeightedAverage:
    """纯函数：加权平均单位成本"""

    @pytest.mark.parametrize("qty, total, expected, label", [
        pytest.param(Decimal("10"), Decimal("100"), Decimal("10"),
                     "基本：100/10=10", id="basic"),
        pytest.param(Decimal("15"), Decimal("180"), Decimal("12"),
                     "混合价：10@10 + 5@16 → 180/15=12", id="mixed_prices"),
        pytest.param(Decimal("0"), Decimal("100"), Decimal("0"),
                     "零库存：返回 0 不抛", id="zero_qty"),
        pytest.param(Decimal("-5"), Decimal("100"), Decimal("0"),
                     "负库存：返回 0 不抛", id="negative_qty"),
    ])
    def test_average_cost(self, qty, total, expected, label):
        """加权平均单位成本 = 总成本 / 数量；零与负数量都归零不抛。"""
        assert weighted_average(qty, total) == expected, label

    @pytest.mark.parametrize("kwargs, expected, label", [
        pytest.param({}, Decimal("33.333333"), "默认 6 位精度", id="default_6"),
        pytest.param({"precision": 2}, Decimal("33.33"), "覆盖为 2 位", id="override_2"),
    ])
    def test_precision(self, kwargs, expected, label):
        """100/3 的量化位数由 precision 控制，默认 6 位。"""
        assert weighted_average(Decimal("3"), Decimal("100"), **kwargs) == expected, label


class TestStraightLineDepreciation:
    """纯函数：年限平均法月折旧"""

    @pytest.mark.parametrize("accumulated, expected, label", [
        pytest.param(Decimal("0"), Decimal("190"), "正常计提：11400/60=190",
                     id="monthly"),
        pytest.param(Decimal("11400"), Decimal("0"), "已提满：返回 0",
                     id="fully_depreciated"),
        pytest.param(Decimal("11300"), Decimal("100"), "尾差封顶：剩余 100 < 月折旧 190",
                     id="last_month_capped"),
    ])
    def test_monthly_depreciation(self, accumulated, expected, label):
        """原值 12000、残值率 5%、60 个月，三种累计已提状态各钉一个分支。"""
        got = straight_line_depreciation(
            Decimal("12000"), 60, accumulated, Decimal("0.05"))
        assert got == expected, label

    def test_zero_useful_life_returns_zero(self):
        got = straight_line_depreciation(Decimal("12000"), 0, Decimal("0"), Decimal("0.05"))
        assert got == Decimal("0")


class TestWeightedAverageSequence:
    """入库→出库→再入库：经 InventoryEngine 真实链路断言单价（报告 C4 场景①）"""

    def test_inbound_outbound_replenish(self, db):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        # 入库 10@10（move_date 必须显式传入——L1 零兜底铁律）
        engine.inbound(1, product.id, 10, Decimal("10"), "purchase", 101,
                       operator="fixture-stock", move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        assert inv.quantity_l4 == Decimal("10")
        assert inv.average_cost_l4 == Decimal("10")

        # 再入库 5@16 → (100+80)/15 = 12
        engine.inbound(1, product.id, 5, Decimal("16"), "purchase", 102,
                       operator="fixture-stock", move_date=datetime(2026, 6, 2))
        assert inv.quantity_l4 == Decimal("15")
        assert inv.average_cost_l4 == Decimal("12")

        # 出库 4 → 按加权平均 12 结转，剩 11 件 / 132 元
        unit_cost = engine.outbound(1, product.id, 4, "sale", 201,
                                    operator="fixture-stock", move_date=datetime(2026, 6, 3))
        assert unit_cost == Decimal("12")
        assert inv.quantity_l4 == Decimal("11")
        assert inv.total_value_l4 == Decimal("132")

        # 再入库 1@13 → 12 件 / 145 元，单价 12.083333
        engine.inbound(1, product.id, 1, Decimal("13"), "purchase", 103,
                       operator="fixture-stock", move_date=datetime(2026, 6, 4))
        assert inv.quantity_l4 == Decimal("12")
        assert inv.total_value_l4 == Decimal("145")
        # 与纯函数独立互证：缓存单价 == weighted_average(Σ数量, Σ价值)
        assert inv.average_cost_l4 == weighted_average(Decimal("12"), Decimal("145"))
        assert inv.average_cost_l4 == Decimal("12.083333")
