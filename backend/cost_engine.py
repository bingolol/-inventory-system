"""成本引擎 — 内部计算真相源 (L2)

从原始凭证 (StockMove, L2) 计算移动加权平均成本。
产出为 L2 内部计算真相源，供 Inventory (L4 缓存) 和 AccountMove COGS 消费。

追溯链: Invoice(L1) → StockMove(L2) → CostEngine(L2) → AccountMove COGS
"""
from decimal import Decimal

from errors import BusinessError, ErrorCode
from utils.price import line_amount_from, quantize, quantize_to


def stock_reversal_cost(move, quantity):
    """整行按原流水总成本冲回。只有部分数量才按折算后的单价分摊。"""
    if move.quantity_l1 is None or move.total_cost_l2 is None:
        missing = "quantity_l1" if move.quantity_l1 is None else "total_cost_l2"
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": f"StockMove.{missing}", "field_label": "原始库存流水的数量或金额"},
        )
    original_qty = abs(Decimal(str(move.quantity_l1)))
    if original_qty == 0:
        raise BusinessError(code=ErrorCode.INVENTORY_COST_BASIS_INVALID,
                            data={"details": f"库存流水 #{move.id} 的数量为零，不能按数量冲回"})
    original_cost = Decimal(str(move.total_cost_l2))
    unit_cost = weighted_average(original_qty, original_cost)
    amount = original_cost if quantity == original_qty else line_amount_from(quantity, unit_cost)
    return unit_cost, amount


def weighted_average(total_qty: Decimal, total_value: Decimal, precision: int = 6) -> Decimal:
    """计算加权平均成本 = total_value / total_qty。

    入参:
        total_qty: 当前库存量
        total_value: 当前库存总价值
        precision: 小数精度 (默认 6 位)

    出参:
        加权平均单位成本。qty <= 0 时返回 Decimal("0")。

    调用方职责: 入参 total_qty/total_value 由调用方从 StockMove 序列 Σ 计算，
    出参可对照 Inventory 缓存或 AccountMove COGS 做独立验证。
    """
    if total_qty <= 0:
        return Decimal("0")
    return quantize_to(total_value / total_qty, precision)


def straight_line_depreciation(original: Decimal, useful_life: int,
                               accumulated: Decimal, salvage_rate: Decimal) -> Decimal:
    """年限平均法月折旧/摊销额

    useful_life 为**月**数，月折旧额 = (原值×(1-残值率)) / 月数。
    已满额返回 0。

    salvage_rate 为必填参数（L3 政策配置），调用方必须显式传入，
    避免遗漏导致按无残值全额折旧。
    """
    if useful_life <= 0:
        return Decimal("0")
    # AS-05：先按原精度除以月数，不能先将折旧总额取分再算月额。
    depreciable = original * (Decimal("1") - salvage_rate)
    monthly = quantize(depreciable / useful_life)
    remaining = quantize(depreciable) - accumulated
    if remaining <= 0:
        return Decimal("0")
    return min(monthly, remaining)
