"""#332 整单总价（total_price）差额分配的真覆盖

两条分配路径（backend/crud/orders.py）：
- 销售口径 A：apply_gross_total（crud/orders.py:39）——锁定含税总额，
  按原净额比例分摊到各行并改写 6 位单价，反算行税额；
- 采购：_distribute_total_price（crud/orders.py:126）——把整单总价与
  明细合计的差额按策略摊回各行单价。

四个场景（全零价行 / 部分零价行 / 全有价按比例 / 单价 6 位精度）在两条
路径上各钉一遍；期望值均按实现公式手工推演（round 全部 ROUND_HALF_UP）：
- split_amounts(g, r)[0] = round(g / (1+r), 2)（utils/price.py:127）
- tax_from_rate(x, r)   = round(x * r, 2)      （utils/price.py:99）
- 单价量子 MONEY_QUANT = 0.000001（6 位，utils/price.py:30）

注意边界：0 单价行在 schema 层显式拒绝（schemas/order.py PurchaseItemCreate
.unit_price gt=0），所以采购路径的零价行分支只被历史单据重算触发；
本文件同时钉住这个「新数据不可达」边界。
"""
from decimal import Decimal

import pytest

from crud.orders import apply_gross_total, _distribute_total_price
from utils.price import MONEY_QUANT

Q2 = Decimal("0.01")


def _sale_item(qty, price, rate="0.13"):
    """销售路径 items_data 形态（_intake._calculate_items 的产物）：
    total_price_l1 = round(qty * price, 2)。"""
    price = Decimal(str(price))
    return {
        "product_id": 0,
        "quantity_l1": qty,
        "unit_price_l1": price,
        "tax_rate_l1": Decimal(str(rate)),
        "total_price_l1": (Decimal(str(qty)) * price).quantize(Q2, rounding="ROUND_HALF_UP"),
    }


def _purchase_item(qty, price, rate="0.13"):
    """采购路径 items_data 形态（PurchaseItemCreate.to_orm_kwargs 的产物）。"""
    item = _sale_item(qty, price, rate)
    item.pop("product_id")
    return item


def _assert_price_6digits(unit_price):
    """6 位单价断言：等于自身按 MONEY_QUANT 量化后的值（不是 2 位也不是 4 位）。"""
    assert unit_price == unit_price.quantize(MONEY_QUANT), (
        f"单价 {unit_price} 未按 6 位量子对齐（MONEY_QUANT={MONEY_QUANT}）")


# ═══════════════════════════════════════════════════════════
# 销售路径：apply_gross_total（口径 A，crud/orders.py:39-125）
# ═══════════════════════════════════════════════════════════

class TestApplyGrossTotalSale:
    """销售：锁定含税总额，分摊后改写单价并反算行税额。

    不变量（crud/orders.py:44-47 文档声明，保存后误差必须为 0）：
      1. Σ item.total_price_l1 + 行税额合计 == gross_total
      2. item.total_price_l1 == round(unit_price_l1 * quantity_l1, 2)
    """

    def test_all_have_price_proportional(self):
        """③ 全有价：按原净额比例分摊，末行吸收尾差（crud/orders.py:79-89）。

        两行：qty 10 × 10 = 100，qty 1 × 5 = 5；gross 113.00，税率 0.13。
        净额池 = split_amounts(113, 0.13)[0] = 100.00；
        前行 share = round(100 × 100/105, 2) = 95.24，末行吸收 4.76；
        前行单价 = round(95.24/10, 6) = 9.524000；
        末行 residual 5.38 有精确解 net 4.76（tax 0.62），单价 4.760000。
        """
        items = [_sale_item(10, "10.00"), _sale_item(1, "5.00")]
        tax = apply_gross_total(items, Decimal("113.00"))

        assert items[0]["unit_price_l1"] == Decimal("9.524000")
        assert items[0]["total_price_l1"] == Decimal("95.24")
        assert items[1]["unit_price_l1"] == Decimal("4.760000")
        assert items[1]["total_price_l1"] == Decimal("4.76")
        assert tax == Decimal("13.00")

        for it in items:
            _assert_price_6digits(it["unit_price_l1"])
            # 不变量 2：行净额 == round(单价 × 数量, 2)
            assert it["total_price_l1"] == (
                it["unit_price_l1"] * Decimal(str(it["quantity_l1"]))
            ).quantize(Q2, rounding="ROUND_HALF_UP")
        # 不变量 1：Σ 行净额 + 整单税 == gross（误差 0）
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) + tax == Decimal("113.00")

    def test_all_zero_price_degrades_to_quantity_weights(self):
        """① 全零价行：权重合计 ≤ 0 退化为按数量分摊（crud/orders.py:60-62）。

        两行 qty 10/5（数量不等，与「每行权重 1 平分」可区分），单价全 0
        → total_price_l1 全 0 → 权重退化按数量；gross 113.00，税率 0.13。
        净额池 100.00：share = 100×10/15 = 66.67 / 33.33，税 8.67+4.33
        = 13.00 → 收敛；单价 round(66.67/10, 6) = 6.667000、
        round(33.33/5, 6) = 6.666000。
        """
        items = [_sale_item(10, "0.00"), _sale_item(5, "0.00")]
        tax = apply_gross_total(items, Decimal("113.00"))

        assert items[0]["unit_price_l1"] == Decimal("6.667000")
        assert items[0]["total_price_l1"] == Decimal("66.67")
        assert items[1]["unit_price_l1"] == Decimal("6.666000")
        assert items[1]["total_price_l1"] == Decimal("33.33")
        assert tax == Decimal("13.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) + tax == Decimal("113.00")

    def test_partial_zero_price_zero_row_keeps_zero_when_not_last(self):
        """② 部分零价行（零价行非末位）：零价行权重 0 → share 0，保持零价，
        不参与分摊也不吸收尾差（crud/orders.py:59 weights = 原 total_price；
        79-89 比例分摊与末行残差都只落在有价行之间）。

        三行：有价 qty 10 × 10（w 100）、零价 qty 5（w 0）、有价 qty 1 × 5
        （w 5）；gross 113.00，税率 0.13。权重和 = 105（只含有价行）；
        净额池 100.00：share = 95.24 / 0.00 / 4.76，税 12.38 + 0 + 0.62
        = 13.00 → 收敛；residual = 113 - 107.62 - 5.38 = 0，末行精确解 0。
        """
        items = [_sale_item(10, "10.00"), _sale_item(5, "0.00"), _sale_item(1, "5.00")]
        tax = apply_gross_total(items, Decimal("113.00"))

        assert items[0]["unit_price_l1"] == Decimal("9.524000")
        assert items[0]["total_price_l1"] == Decimal("95.24")
        assert items[1]["unit_price_l1"] == Decimal("0.000000")
        assert items[1]["total_price_l1"] == Decimal("0.00")
        assert items[2]["unit_price_l1"] == Decimal("4.760000")
        assert items[2]["total_price_l1"] == Decimal("4.76")
        assert tax == Decimal("13.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) + tax == Decimal("113.00")

    def test_partial_zero_price_last_row_keeps_zero_no_residual(self):
        """② 部分零价行（零价行是末位）：零价末行权重 0，share = 净额池
        减前行份额；本例仅一行有价且整除，末行保持零价
        （crud/orders.py:79-89）。

        两行：有价 qty 10 × 10（w 100，rate 0.13）、零价 qty 5（w 0）；
        gross 113.00。权重和 = 100；净额池 100.00：前行 share = 100%（
        100/100），末行 share = 0.00；税 13.00 → 收敛；residual = 0。
        """
        items = [_sale_item(10, "10.00"), _sale_item(5, "0.00")]
        tax = apply_gross_total(items, Decimal("113.00"))

        assert items[0]["unit_price_l1"] == Decimal("10.000000")
        assert items[0]["total_price_l1"] == Decimal("100.00")
        assert items[1]["unit_price_l1"] == Decimal("0.000000")
        assert items[1]["total_price_l1"] == Decimal("0.00")
        assert tax == Decimal("13.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) + tax == Decimal("113.00")

    def test_last_line_absorbs_rounding_residual(self):
        """末行吸收分摊尾差（crud/orders.py:79-89：前 n-1 行按权重 2 位舍入，
        末行 share = net_pool - Σ 前行；100-112 末行按 residual 解净额）。

        三行全有价：qty 10 × 10（w 100）、qty 1 × 5（w 5）、qty 1 × 0.01
        （w 0.01，末行）；gross 113.01 → 净额池 split_amounts(113.01, 0.13)[0]
        = round(100.0088, 2) = 100.01；share = 95.24 / 4.76 / 100.01-95.24-4.76
        = 0.01（尾差落末行）；税 12.38 + 0.62 + 0.00 = 13.00 → 收敛；
        residual = 113.01 - 107.62 - 5.38 = 0.01，末行精确解 net 0.01，
        单价 0.010000。
        """
        items = [_sale_item(10, "10.00"), _sale_item(1, "5.00"), _sale_item(1, "0.01")]
        tax = apply_gross_total(items, Decimal("113.01"))

        assert items[0]["total_price_l1"] == Decimal("95.24")
        assert items[1]["total_price_l1"] == Decimal("4.76")
        assert items[2]["unit_price_l1"] == Decimal("0.010000")
        assert items[2]["total_price_l1"] == Decimal("0.01")
        assert tax == Decimal("13.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) + tax == Decimal("113.01")

    def test_unit_price_precision_six_digits(self):
        """④ 单价 6 位精度：单价除法按 MONEY_QUANT（0.000001）量化
        （crud/orders.py:95 unit = round(share/qty, 6)；utils/price.py:30）。

        单行 qty 3，gross 113.00 → 净额 100.00，单价 round(100/3, 6)
        = 33.333333（6 位，非 2 位 33.33 / 4 位 33.3333）。
        """
        items = [_sale_item(3, "0.00")]
        tax = apply_gross_total(items, Decimal("113.00"))

        assert items[0]["unit_price_l1"] == Decimal("33.333333")
        assert items[0]["unit_price_l1"].as_tuple().exponent == -6, (
            f"单价小数位应为 6 位，实际 {items[0]['unit_price_l1']}")
        # 回乘不变量：6 位单价 × 数量 2 位舍入回到行净额（crud/orders.py:96-97）
        assert items[0]["total_price_l1"] == (
            items[0]["unit_price_l1"] * Decimal("3")).quantize(Q2, rounding="ROUND_HALF_UP")
        assert items[0]["total_price_l1"] == Decimal("100.00")
        assert tax == Decimal("13.00")


# ═══════════════════════════════════════════════════════════
# 采购路径：_distribute_total_price（crud/orders.py:126-177）
# ═══════════════════════════════════════════════════════════

class TestDistributeTotalPricePurchase:
    """采购：把整单总价与明细合计的差额摊回各行单价。

    策略（crud/orders.py:128-137 文档声明）：
    - 存在 unit_price==0 的行：按数量加权分给这些行（历史兼容分支，
      新数据在 schema 层被 gt=0 拒绝，见 TestZeroPriceSchemaGuard）；
    - 全有价：按金额比例分配（整体打折/加价）；
    - 尾差给最后一行，确保合计精确。
    """

    def test_all_have_price_proportional(self):
        """③ 全有价：按金额比例整体打折，尾差给末行（crud/orders.py:154-166）。

        两行 100 + 5 = 105，target 84.75：
        前行 new_line = round(84.75 × 100/105, 2) = 80.71，单价 8.071000；
        末行 = 84.75 - 80.71 = 4.04，单价 4.040000。
        """
        items = [_purchase_item(10, "10.00"), _purchase_item(1, "5.00")]
        _distribute_total_price(items, Decimal("84.75"))

        assert items[0]["unit_price_l1"] == Decimal("8.071000")
        assert items[0]["total_price_l1"] == Decimal("80.71")
        assert items[1]["unit_price_l1"] == Decimal("4.040000")
        assert items[1]["total_price_l1"] == Decimal("4.04")
        # 合计精确 == target（尾差给末行的目的）
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) == Decimal("84.75")

    def test_all_zero_price_rows_share_by_quantity(self):
        """① 全零价行：按数量加权分配给零价行，尾差给最后一个零价行
        （crud/orders.py:140-153）。

        两行 qty 10/5 全零价，target 150：
        前零价行 share = round(150×10/15, 2) = 100.00，单价 10.000000；
        末零价行 = 150 - 100 = 50.00，单价 10.000000。
        """
        items = [_purchase_item(10, "0.00"), _purchase_item(5, "0.00")]
        _distribute_total_price(items, Decimal("150.00"))

        assert items[0]["unit_price_l1"] == Decimal("10.000000")
        assert items[0]["total_price_l1"] == Decimal("100.00")
        assert items[1]["unit_price_l1"] == Decimal("10.000000")
        assert items[1]["total_price_l1"] == Decimal("50.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) == Decimal("150.00")

    def test_partial_zero_price_only_zero_rows_take_diff(self):
        """② 部分零价行：差额只摊给零价行，有价行不动
        （crud/orders.py:140-153 零价分支只遍历 zero_price_indices）。

        行 0 有价 qty 10 × 5 = 50 不动；行 1/2 零价 qty 4/6，target 200：
        行 1 share = round(150×4/10, 2) = 60.00，单价 15.000000；
        行 2（末零价行）= 200 - 50 - 60 = 90.00，单价 15.000000。
        """
        items = [_purchase_item(10, "5.00"), _purchase_item(4, "0.00"), _purchase_item(6, "0.00")]
        _distribute_total_price(items, Decimal("200.00"))

        assert items[0]["unit_price_l1"] == Decimal("5.00")
        assert items[0]["total_price_l1"] == Decimal("50.00")
        assert items[1]["unit_price_l1"] == Decimal("15.000000")
        assert items[1]["total_price_l1"] == Decimal("60.00")
        assert items[2]["unit_price_l1"] == Decimal("15.000000")
        assert items[2]["total_price_l1"] == Decimal("90.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) == Decimal("200.00")

    def test_partial_zero_price_single_zero_row_takes_all_diff(self):
        """② 部分零价行（单零价行）：除末位规则外，唯一零价行即末位，
        拿走全部差额（crud/orders.py:145-153，[:-1] 切片为空 + 末行吸收）。

        行 0 有价 50 不动，行 1 零价 qty 5，target 150 → 行 1 = 100.00，
        单价 20.000000。
        """
        items = [_purchase_item(10, "5.00"), _purchase_item(5, "0.00")]
        _distribute_total_price(items, Decimal("150.00"))

        assert items[0]["unit_price_l1"] == Decimal("5.00")
        assert items[0]["total_price_l1"] == Decimal("50.00")
        assert items[1]["unit_price_l1"] == Decimal("20.000000")
        assert items[1]["total_price_l1"] == Decimal("100.00")
        assert sum(Decimal(str(it["total_price_l1"])) for it in items) == Decimal("150.00")

    def test_unit_price_precision_six_digits(self):
        """④ 单价 6 位精度：单价 = round(分摊额 / 数量, 6)
        （crud/orders.py:151-152、159-160；utils/price.py:30）。

        单行 qty 3 × 10 = 30，target 100 → 末行 100.00，
        单价 round(100/3, 6) = 33.333333。
        """
        items = [_purchase_item(3, "10.00")]
        _distribute_total_price(items, Decimal("100.00"))

        assert items[0]["unit_price_l1"] == Decimal("33.333333")
        assert items[0]["unit_price_l1"].as_tuple().exponent == -6, (
            f"单价小数位应为 6 位，实际 {items[0]['unit_price_l1']}")
        assert items[0]["total_price_l1"] == Decimal("100.00")

    def test_no_distribution_when_target_equals_raw(self):
        """target == 明细合计时直接返回，不改任何行（crud/orders.py:133-134）。"""
        items = [_purchase_item(10, "10.00"), _purchase_item(1, "5.00")]
        before = [(it["unit_price_l1"], it["total_price_l1"]) for it in items]
        _distribute_total_price(items, Decimal("105.00"))
        assert [(it["unit_price_l1"], it["total_price_l1"]) for it in items] == before


# ═══════════════════════════════════════════════════════════
# 边界守卫：0 单价行在 schema 层显式拒绝（#255）
# ═══════════════════════════════════════════════════════════

class TestZeroPriceSchemaGuard:
    """0 单价新数据在 schema 层被拒（schemas/order.py PurchaseItemCreate
    .unit_price gt=0 / SaleItemCreate 同口径）——采购路径的零价行分支
    （crud/orders.py:140-153）只对历史单据重算可达，不是新数据入口。"""

    def test_purchase_item_schema_rejects_zero_price(self):
        from schemas.order import PurchaseItemCreate
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            PurchaseItemCreate(
                product_id=1, quantity=1, unit_price=Decimal("0"),
                tax_rate=Decimal("0.13"),
            )
        assert "greater_than" in str(exc_info.value)

    def test_sale_item_schema_rejects_zero_price(self):
        from schemas.order import SaleItemCreate
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            SaleItemCreate(
                product_id=1, quantity=1, unit_price=Decimal("0"),
                tax_rate=Decimal("0.13"),
            )
        assert "greater_than" in str(exc_info.value)
