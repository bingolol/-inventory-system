"""层 1：增值税政策事实源 — 唯一真相源

所有增值税税率/门槛/减免规则集中于此。每个常量带生效起止日期 + 法规文号。
业务代码不得硬编码 Decimal("0.01") / Decimal("0.13") / Decimal("300000") 等字面量。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional

from errors import BusinessError, ErrorCode
from enums import VatFilingCycle


@dataclass(frozen=True)
class PolicyFact:
    """不可变政策事实"""
    value: Decimal
    effective_from: date
    effective_to: date
    legal_basis: str
    note: str

    def is_effective(self, ref_date: Optional[date] = None) -> bool:
        """该政策事实在给定属期是否生效；不传属期按今天判断。

        这是事实对象的判定方法，属期由**取档入口**（resolve_* / load_*）负责强制传入；
        本方法保留「不传按今天」的既定行为（#196 口径），改口径需另票裁决。
        """
        ref = ref_date or date.today()
        return self.effective_from <= ref <= self.effective_to


# ═══════════════ 小规模纳税人 ═══════════════

VAT_SMALL_SCALE_SYNDICATED_RATE = PolicyFact(
    value=Decimal("0.03"),
    effective_from=date(2009, 1, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="增值税暂行条例第十二条",
    note="小规模纳税人法定征收率 3%"
)

VAT_SMALL_SCALE_REDUCED_RATE_2023_2025 = PolicyFact(
    value=Decimal("0.01"),
    effective_from=date(2023, 1, 1),
    effective_to=date(2025, 12, 31),
    legal_basis="财政部 税务总局公告2023年第19号第二条",
    note="3% 征收率减按 1%；2023—2025 年适用",
)

VAT_SMALL_SCALE_REDUCED_RATE_2026_2027 = PolicyFact(
    value=Decimal("0.01"),
    effective_from=date(2026, 1, 1),
    effective_to=date(2027, 12, 31),
    legal_basis="财政部 税务总局公告2026年第10号",
    note="3% 征收率减按 1%；2026—2027 年适用",
)

# 兼容旧导入：1% 减征资格按所属期选择，具体依据见上面两条期间事实。
VAT_SMALL_SCALE_REDUCED_RATE = PolicyFact(
    value=Decimal("0.01"),
    effective_from=date(2023, 1, 1),
    effective_to=date(2027, 12, 31),
    legal_basis="分期间适用：2023年第19号（2023—2025）、2026年第10号（2026—2027）",
    note="1% 减征资格按所属期选择；具体依据见同名期间事实",
)


@dataclass(frozen=True)
class SmallScaleVATPolicy:
    """小规模纳税人某一期间适用的增值税政策事实。

    起征点边界必须由 threshold_inclusive 决定，禁止调用方另写 </<=：
    2023—2025 年月销售额不超过10万元或季度不超过30万元（含本数）免征；
    2026—2027 年未达到对应门槛免征，正好达到则全额计税。
    """
    key: str
    effective_from: date
    effective_to: date
    quarterly_threshold: Decimal
    monthly_threshold: Decimal
    # True＝免征含本数（销售额≤阈值免征，“达到起征点”判 >）；False＝未达到才免征（达到含本数，判 >=）。
    exemption_includes_threshold: bool
    standard_rate: Decimal
    reduced_rate: Decimal
    legal_basis: str
    official_urls: tuple
    note: str

    @property
    def threshold_inclusive(self) -> bool:
        """兼容旧序列化/调用名，语义等同 exemption_includes_threshold。"""
        return self.exemption_includes_threshold

    def is_effective(self, ref_date: date) -> bool:
        return self.effective_from <= ref_date <= self.effective_to

    def threshold_for_cycle(self, filing_cycle: str = VatFilingCycle.QUARTERLY) -> Decimal:
        if filing_cycle == VatFilingCycle.MONTHLY:
            return self.monthly_threshold
        if filing_cycle == VatFilingCycle.QUARTERLY:
            return self.quarterly_threshold
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "无效增值税申报周期"})

    def is_at_or_above_threshold(self, quarterly_sales: Decimal,
                                 filing_cycle: str = VatFilingCycle.QUARTERLY) -> bool:
        sales = Decimal(str(quarterly_sales))
        threshold = self.threshold_for_cycle(filing_cycle)
        if self.exemption_includes_threshold:
            return sales > threshold
        return sales >= threshold

    def threshold_rule_text(self, filing_cycle: str = VatFilingCycle.QUARTERLY) -> str:
        threshold = f"{self.threshold_for_cycle(filing_cycle):,.0f}"
        unit = "月度" if filing_cycle == VatFilingCycle.MONTHLY else "季度"
        if self.exemption_includes_threshold:
            return f"{unit}销售额不超过 {threshold} 元（含本数）免征"
        return f"{unit}销售额未达到 {threshold} 元免征；正好达到 {threshold} 元即全额计税"

    def special_invoice_rule_text(self) -> str:
        reduced = int(self.reduced_rate * 100)
        standard = int(self.standard_rate * 100)
        return f"专票按交易选择减按 {reduced}% 或放弃减税按 {standard}%"


SMALL_SCALE_VAT_POLICY_2023_2025 = SmallScaleVATPolicy(
    key="2023-2025",
    effective_from=date(2023, 1, 1),
    effective_to=date(2025, 12, 31),
    quarterly_threshold=Decimal("300000"),
    monthly_threshold=Decimal("100000"),
    exemption_includes_threshold=True,
    standard_rate=Decimal("0.03"),
    reduced_rate=Decimal("0.01"),
    legal_basis="财政部 税务总局公告2023年第1号、2023年第19号；国家税务总局公告2023年第1号",
    official_urls=(
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5201984/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210457/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5196798/content.html",
    ),
    note="月销售额不超过10万元或季度不超过30万元（含本数）免征；3%减按1%；专票可按交易选择1%或3%",
)

SMALL_SCALE_VAT_POLICY_2026_2027 = SmallScaleVATPolicy(
    key="2026-2027",
    effective_from=date(2026, 1, 1),
    effective_to=date(2027, 12, 31),
    quarterly_threshold=Decimal("300000"),
    monthly_threshold=Decimal("100000"),
    exemption_includes_threshold=False,
    standard_rate=Decimal("0.03"),
    reduced_rate=Decimal("0.01"),
    legal_basis="《增值税法》第二十三条、第二十七条；财政部 税务总局公告2026年第10号；国家税务总局公告2026年第4号",
    official_urls=(
        "https://fgk.chinatax.gov.cn/zcfgk/c100009/c5237365/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247434/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5247426/content.html",
    ),
    note="月销售额未达到10万元或季度未达到30万元免征，正好达到则全额计税；3%减按1%；专票可按交易选择1%或3%",
)


def resolve_small_scale_vat_policy(ref_date: Optional[date] = None) -> SmallScaleVATPolicy:
    """返回所属期适用的小规模增值税政策；2022 及以前显式报错。

    属期缺省时**不回落今天**：政策按 2023-2025 / 2026-2027 切档，拿当前日期去
    套历史属期会取到错误档位（§2.9 禁止 now()/today() 回退）。
    """
    if ref_date is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "ref_date", "field_label": "所属期"},
        )
    ref = ref_date
    if ref < SMALL_SCALE_VAT_POLICY_2023_2025.effective_from:
        raise BusinessError(
            code=ErrorCode.VAT_POLICY_PERIOD_UNSUPPORTED,
            data={"ref_date": ref.isoformat()},
        )
    if SMALL_SCALE_VAT_POLICY_2023_2025.is_effective(ref):
        return SMALL_SCALE_VAT_POLICY_2023_2025
    if SMALL_SCALE_VAT_POLICY_2026_2027.is_effective(ref):
        return SMALL_SCALE_VAT_POLICY_2026_2027
    raise PolicyExpiredError("SMALL_SCALE_VAT_POLICY", SMALL_SCALE_VAT_POLICY_2026_2027.effective_to, ref)


def is_small_scale_at_or_above_threshold(
    quarterly_sales: Decimal,
    ref_date: Optional[date] = None,
) -> bool:
    """小规模季度销售额是否达到起征点 — 全系统唯一比较入口。"""
    return resolve_small_scale_vat_policy(ref_date).is_at_or_above_threshold(quarterly_sales)


def describe_small_scale_vat_policy(ref_date: Optional[date] = None,
                                    filing_cycle: str = VatFilingCycle.QUARTERLY) -> str:
    """生成所属期政策口径说明，供 MCP/会计指引复用。"""
    policy = resolve_small_scale_vat_policy(ref_date)
    reduced = int(policy.reduced_rate * 100)
    return (
        f"{policy.key}：{policy.threshold_rule_text(filing_cycle)}；3% 征收率减按 {reduced}%；"
        f"{policy.special_invoice_rule_text()}。依据：{policy.legal_basis}"
    )

VAT_SMALL_SCALE_ANNUAL_THRESHOLD = PolicyFact(
    value=Decimal("5000000"),
    effective_from=date(2018, 5, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2018〕33 号",
    note="年应征增值税销售额 ≤500 万可认定为小规模纳税人"
)


def ordinary_exemption_transfer_amount(policy: SmallScaleVATPolicy, ordinary_revenue,
                                      ordinary_tax_booked, *, ordinary_exempt: bool) -> Decimal:
    """普票实际入账税额与当期减征税率的共同上限；不产生负数减免结转。"""
    if not ordinary_exempt:
        return Decimal("0")
    cent = Decimal("0.01")
    booked = Decimal(str(ordinary_tax_booked)).quantize(cent, rounding=ROUND_HALF_UP)
    reduced = (Decimal(str(ordinary_revenue)) * policy.reduced_rate).quantize(cent, rounding=ROUND_HALF_UP)
    return max(Decimal("0"), min(booked, reduced))


# ═══════════════ 一般纳税人 ═══════════════

VAT_GENERAL_DEFAULT_RATE = PolicyFact(
    value=Decimal("0.13"),
    effective_from=date(2019, 4, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财政部 税务总局 海关总署公告 2019 年第 39 号",
    note="一般纳税人增值税基本税率 13%"
)

VAT_GENERAL_RATE_9 = PolicyFact(
    value=Decimal("0.09"),
    effective_from=date(2019, 4, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财政部 税务总局 海关总署公告 2019 年第 39 号",
    note="一般纳税人 9% 税率（农产品/不动产/运输等）"
)

VAT_GENERAL_RATE_6 = PolicyFact(
    value=Decimal("0.06"),
    effective_from=date(2016, 5, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2016〕36 号",
    note="一般纳税人 6% 税率（现代服务业/金融服务等）"
)

VAT_ZERO_RATE = PolicyFact(
    value=Decimal("0"),
    effective_from=date(1994, 1, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="增值税暂行条例第二条",
    note="零税率（出口/免税项目）"
)


# ═══════════════ 发票税率校验 ═══════════════

def validate_small_scale_invoice_rate(
    policy: SmallScaleVATPolicy,
    invoice_type: str,
    rate: Decimal,
    invoice_no: str,
) -> None:
    """校验小规模销项发票税率；不在自动支持范围时给出结构化错误。"""
    type_value = getattr(invoice_type, "value", invoice_type)
    if type_value == "special":
        allowed = {policy.reduced_rate, policy.standard_rate}
        allowed_text = f"仅 {int(policy.reduced_rate * 100)}%/{int(policy.standard_rate * 100)}%"
        label = "专用发票"
        hint = f"专用发票仅支持 {int(policy.reduced_rate * 100)}%/{int(policy.standard_rate * 100)}%"
    else:
        allowed = {VAT_ZERO_RATE.value, policy.reduced_rate}
        allowed_text = f"仅 0/{int(policy.reduced_rate * 100)}%"
        label = "普通发票"
        hint = f"{int(policy.standard_rate * 100)}% 放弃减税请开具专用发票"
    if rate not in allowed:
        raise BusinessError(
            code=ErrorCode.VAT_INVOICE_RATE_UNSUPPORTED,
            data={
                "invoice_type_label": label,
                "invoice_no": invoice_no,
                "rate": str(rate),
                "allowed": allowed_text,
                "hint": hint,
            },
        )


# ═══════════════ 合法税率集合 ═══════════════

VAT_LEGAL_RATES: Dict[str, tuple[PolicyFact, ...]] = {
    "0.13": (VAT_GENERAL_DEFAULT_RATE,),
    "0.09": (VAT_GENERAL_RATE_9,),
    "0.06": (VAT_GENERAL_RATE_6,),
    "0.03": (VAT_SMALL_SCALE_SYNDICATED_RATE,),
    "0.01": (VAT_SMALL_SCALE_REDUCED_RATE_2023_2025, VAT_SMALL_SCALE_REDUCED_RATE_2026_2027),
    "0": (VAT_ZERO_RATE,),
}


def get_legal_rate_values() -> set:
    """返回合法税率 Decimal 值集合（供 runtime_checks 使用）"""
    return {fact.value for facts in VAT_LEGAL_RATES.values() for fact in facts}


# ═══════════════ 时效守护 ═══════════════

class PolicyExpiredError(BusinessError):
    """政策已到期；保持既有异常类型名，但走统一 BusinessError 通道。"""
    def __init__(self, fact_name: str, effective_to: date, ref_date: date):
        self.fact_name = fact_name
        self.effective_to = effective_to
        self.ref_date = ref_date
        super().__init__(
            code=ErrorCode.VAT_POLICY_EXPIRED,
            data={
                "fact_name": fact_name,
                "effective_to": effective_to.isoformat(),
                "ref_date": ref_date.isoformat(),
            },
        )


@dataclass(frozen=True)
class VATFacts:
    """某一时点的有效增值税政策快照"""
    small_scale_syndicated_rate: Decimal
    small_scale_reduced_rate: Decimal
    small_scale_quarterly_exemption: Decimal
    general_default_rate: Decimal
    legal_rates: dict
    ref_date: date
    small_scale_policy_period: str = ""
    # True＝销售额≤阈值仍免征；False＝正好达到阈值即全额计税。
    small_scale_threshold_inclusive: bool = False
    small_scale_legal_basis: str = ""
    small_scale_official_urls: tuple = ()
    small_scale_monthly_exemption: Optional[Decimal] = None


def load_vat_facts(ref_date: Optional[date] = None) -> VATFacts:
    """加载某一时点有效的增值税政策。

    小规模口径按所属期切换到 2023—2025 / 2026—2027 两套事实；
    2022 年及以前抛 VAT_POLICY_PERIOD_UNSUPPORTED，2028 年起抛 PolicyExpiredError。
    属期缺省时由 resolve_small_scale_vat_policy 抛 TRUTH_SOURCE_FIELD_MISSING，
    不回落今天。
    """
    if ref_date is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "ref_date", "field_label": "所属期"},
        )
    ref = ref_date
    small_scale_policy = resolve_small_scale_vat_policy(ref)

    facts = [
        ("VAT_SMALL_SCALE_SYNDICATED_RATE", VAT_SMALL_SCALE_SYNDICATED_RATE),
        ("VAT_GENERAL_DEFAULT_RATE", VAT_GENERAL_DEFAULT_RATE),
    ]

    for name, fact in facts:
        if not fact.is_effective(ref):
            raise PolicyExpiredError(name, fact.effective_to, ref)

    effective_legal_rates = {}
    for rate, facts in VAT_LEGAL_RATES.items():
        effective = [fact for fact in facts if fact.is_effective(ref)]
        if effective:
            effective_legal_rates[rate] = effective[0]

    return VATFacts(
        small_scale_syndicated_rate=VAT_SMALL_SCALE_SYNDICATED_RATE.value,
        small_scale_reduced_rate=small_scale_policy.reduced_rate,
        small_scale_quarterly_exemption=small_scale_policy.quarterly_threshold,
        general_default_rate=VAT_GENERAL_DEFAULT_RATE.value,
        legal_rates=effective_legal_rates,
        ref_date=ref,
        small_scale_policy_period=small_scale_policy.key,
        small_scale_threshold_inclusive=small_scale_policy.exemption_includes_threshold,
        small_scale_legal_basis=small_scale_policy.legal_basis,
        small_scale_official_urls=small_scale_policy.official_urls,
        small_scale_monthly_exemption=small_scale_policy.monthly_threshold,
    )
