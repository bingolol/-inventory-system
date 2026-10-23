"""统一价税分离 + ROUND_HALF_UP 舍入工具

所有涉及含税/不含税转换的业务代码必须通过此模块。
"""
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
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


def allocate_amount(line_amounts, total):
    """正数金额按占比分摊，余分按小数余数分配，保证合计及各行非负。"""
    base = sum(line_amounts)
    exact = [amount / base * total for amount in line_amounts]
    allocated = [amount.quantize(Q2, rounding=ROUND_DOWN) for amount in exact]
    cents = int((quantize(total) - sum(allocated)) / Q2)
    ranked = sorted(range(len(exact)), key=lambda index: (-(exact[index] - allocated[index]), index))
    for index in ranked[:cents]:
        allocated[index] += Q2
    return allocated
