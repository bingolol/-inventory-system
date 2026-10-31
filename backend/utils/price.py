"""统一价税分离 + ROUND_HALF_UP 舍入工具

所有涉及含税/不含税转换的业务代码必须通过此模块。
"""
from decimal import Decimal, ROUND_HALF_UP
from utils import Q2


def _d(v):
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def quantize(x):
    """统一精确保存：ROUND_HALF_UP"""
    return _d(x).quantize(Q2, rounding=ROUND_HALF_UP)


def line_tax_fallback_allowed(line_count: int, total_tax) -> bool:
    """口径11：单行票可用整票税额兜底；整票税额为 0 的多行票允许不填行税额。

    兜底值取整票税额：单行即整票税额；多行零税额时整票税额本身就是 0，
    各行按 0 处理。total_tax 传已确认的整票税额，未知缺失由调用方先行拒绝。
    """
    return line_count == 1 or _d(total_tax) == 0


def tax_from_rate(amount, tax_rate) -> Decimal:
    """正向计税：税额 = 金额 × 税率，ROUND_HALF_UP。

    全系统唯一实现：fixed_assets 行税额、orders intake 行税额兜底、
    开票边界行税额一律经此函数，不得自带 quantize。
    """
    return (_d(amount) * _d(tax_rate)).quantize(Q2, rounding=ROUND_HALF_UP)


def line_amount_from(quantity, unit_price) -> Decimal:
    """明细行金额：行金额 = 数量 × 单价，ROUND_HALF_UP。

    全系统唯一实现：会计引擎行规范化、订单 intake、库存成本等
    数量×单价形态一律经此函数，不得自带无 rounding 的 quantize。
    """
    return (_d(quantity) * _d(unit_price)).quantize(Q2, rounding=ROUND_HALF_UP)


def with_tax_from(amount_without_tax, tax_amount) -> Decimal:
    """含税合成：含税金额 = 不含税金额 + 税额，ROUND_HALF_UP。"""
    return (_d(amount_without_tax) + _d(tax_amount)).quantize(Q2, rounding=ROUND_HALF_UP)


def without_tax_from(amount_with_tax: Decimal, tax_amount: Decimal) -> Decimal:
    """含税金额 - 税额 → 不含税金额（BR-27 合规）"""
    a = _d(amount_with_tax)
    t = _d(tax_amount)
    return (a - t).quantize(Q2, rounding=ROUND_HALF_UP)


def split_amounts(amount_with_tax: Decimal, tax_rate: Decimal):
    """价税分离：含税金额 + 税率 → (不含税金额, 税额)，ROUND_HALF_UP。

    全系统唯一实现（原 mcp_server/tools.py 与 scripts/qiaoyou_sim/helpers.py
    的 _split_amounts 副本已收敛至此）。
    """
    a = _d(amount_with_tax)
    r = _d(tax_rate)
    amount_without_tax = (a / (Decimal("1") + r)).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_amount = (a - amount_without_tax).quantize(Q2, rounding=ROUND_HALF_UP)
    return amount_without_tax, tax_amount
