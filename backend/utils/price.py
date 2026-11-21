"""统一价税分离 + ROUND_HALF_UP 舍入工具

所有涉及含税/不含税转换的业务代码必须通过此模块。
金额校验容差阈值同样在此登记（见下方三档常量），比较语境不得再写 Decimal 字面量。
"""
from decimal import Decimal, ROUND_HALF_UP
from utils import Q2

# ── 金额校验容差分档（G-35 真相源）────────────────────────────────
# 一档：一分。两侧都是已落库、quantize(Q2) 后的金额，差值超过一分即真实口径差，
# 不是舍入尾差。使用方：三段平衡（不含税+税额=价税合计）、行票一致、
# 借贷平衡（AS-01）、银行流水与收付款金额匹配、报表双取数路径互校、
# 红冲累计与原票的覆盖判断。
MONEY_TOLERANCE = Decimal("0.01")

# 二档：两分。报表对账与票面反算链路允许多笔独立舍入叠加的带宽，
# 刻意不收敛成一档：收窄会让原本 matched 的对账行翻未匹配、
# 报表契约 explainable 判定翻红。使用方：报表双源/引擎-SQL 对账
# （reports/engine.py、reports/reconcile.py）、OCR 票面行「数量×单价
# vs 票面不含税」反算（services/invoice_text.py）。
RECONCILE_TOLERANCE = Decimal("0.02")

# 三档：半分界。判「舍入后仍剩实际金额」的下界——严格大于半分才算非零，
# 等于半分是 HALF_UP 舍入的边界值本身，不算金额。使用方：采购折让红冲
# 净额是否需按原采购行/库存/出库分配（services/red_invoice.py、
# commands/orders/_red_cascade.py）。
HALF_CENT_THRESHOLD = Decimal("0.005")

# 精度量子：单位成本/单价除法保留 6 位（库存成本分摊、退货分摊）。
MONEY_QUANT = Decimal("0.000001")

# 税率展示量子：申报税率保留 4 位。
TAX_RATE_QUANT = Decimal("0.0001")

# 报表契约万元档精度：0.0001 万元 = 1 元。
WAN_YUAN_QUANT = Decimal("0.0001")


def _d(v):
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def zero_if_absent(value) -> Decimal:
    """A 类字段语义（NULL 在会计上就是 0）的显式登记函数。

    只用于已在字段状态矩阵登记 A 类语义的真相源字段（如
    分录行只有借/贷一方的 debit_l2/credit_l2：另一侧缺值即 0；
    累计折旧/摊销额：从未计提即 0）。
    缺值折 0 必须经此函数并写字段级说明，不得直接写 `or 0` / `.get(key, 0)`
    ——0 是金额值不是空值，缺值顶 0 必须可 grep、可审计（§2.9）。
    """
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def quantize(x):
    """统一精确保存：ROUND_HALF_UP"""
    return _d(x).quantize(Q2, rounding=ROUND_HALF_UP)


def quantum(digits: int) -> Decimal:
    """精度量子唯一生成处：小数位数 → Decimal 量子。

    除法保留位数不是 2 位时（单位成本 6 位、按精度参数变化的场合）一律由此函数取得量子，
    调用方不得自拼 ``Decimal("0." + "0" * (n - 1) + "1")`` 之类的字符串量子。
    """
    return Decimal(1).scaleb(-digits)


def quantize_to(x, digits: int) -> Decimal:
    """按小数位数量化：ROUND_HALF_UP，量子走 quantum()。"""
    return _d(x).quantize(quantum(digits), rounding=ROUND_HALF_UP)


def minus(left, right) -> Decimal:
    """金额相减唯一实现：两侧 Decimal 化后相减，ROUND_HALF_UP 到分。

    读侧「两个已算好的金额相减」一律经此函数，不得自带 quantize。
    校验式不适用——校验是验证两个已有数是否一致，留在读侧并标 ``@verifies``。
    """
    return (_d(left) - _d(right)).quantize(Q2, rounding=ROUND_HALF_UP)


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
    return minus(amount_with_tax, tax_amount)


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
