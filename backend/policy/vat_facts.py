"""层 1：增值税政策事实源 — 唯一真相源

所有增值税税率/门槛/减免规则集中于此。每个常量带生效起止日期 + 法规文号。
业务代码不得硬编码 Decimal("0.01") / Decimal("0.13") / Decimal("300000") 等字面量。
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Dict, Optional

from errors import BusinessError, ErrorCode


@dataclass(frozen=True)
class PolicyFact:
    """不可变政策事实"""
    value: Decimal
    effective_from: date
    effective_to: date
    legal_basis: str
    note: str

    def is_effective(self, ref_date: Optional[date] = None) -> bool:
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

VAT_SMALL_SCALE_REDUCED_RATE = PolicyFact(
    value=Decimal("0.01"),
    effective_from=date(2023, 1, 1),
    effective_to=date(2027, 12, 31),
    legal_basis="财政部 税务总局公告 2023 年第 19 号；财政部 税务总局公告 2026 年第 10 号（2026 年起）",
    note="小规模纳税人 3% 征收率减按 1%（销售/出租不动产、转让土地使用权等除外），2023—2027 年有效"
)


@dataclass(frozen=True)
class SmallScaleVATPolicy:
    """小规模纳税人某一期间适用的增值税政策事实。

    起征点边界必须由 threshold_inclusive 决定，禁止调用方另写 </<=：
    2023—2025 年季度销售额不超过 30 万元（含本数）免征；
    2026—2027 年未达到 30 万元免征，正好 30 万元属于达到起征点、全额计税。
    """
    key: str
    effective_from: date
    effective_to: date
    quarterly_threshold: Decimal
    threshold_inclusive: bool
    standard_rate: Decimal
    reduced_rate: Decimal
    legal_basis: str
    official_urls: tuple

    def is_effective(self, ref_date: date) -> bool:
        return self.effective_from <= ref_date <= self.effective_to

    def is_at_or_above_threshold(self, quarterly_sales: Decimal) -> bool:
        sales = Decimal(str(quarterly_sales))
        if self.threshold_inclusive:
            return sales > self.quarterly_threshold
        return sales >= self.quarterly_threshold


SMALL_SCALE_VAT_POLICY_2023_2025 = SmallScaleVATPolicy(
    key="2023-2025",
    effective_from=date(2023, 1, 1),
    effective_to=date(2025, 12, 31),
    quarterly_threshold=Decimal("300000"),
    threshold_inclusive=True,
    standard_rate=Decimal("0.03"),
    reduced_rate=Decimal("0.01"),
    legal_basis="财政部 税务总局公告2023年第1号、2023年第19号；国家税务总局公告2023年第1号",
    official_urls=(
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5201984/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210457/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5196798/content.html",
    ),
)

SMALL_SCALE_VAT_POLICY_2026_2027 = SmallScaleVATPolicy(
    key="2026-2027",
    effective_from=date(2026, 1, 1),
    effective_to=date(2027, 12, 31),
    quarterly_threshold=Decimal("300000"),
    threshold_inclusive=False,
    standard_rate=Decimal("0.03"),
    reduced_rate=Decimal("0.01"),
    legal_basis="《增值税法》第二十三条、第二十七条；财政部 税务总局公告2026年第10号；国家税务总局公告2026年第4号",
    official_urls=(
        "https://fgk.chinatax.gov.cn/zcfgk/c100009/c5237365/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247434/content.html",
        "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5247426/content.html",
    ),
)


class SmallScaleVATPolicyUnsupportedError(BusinessError):
    """2022 年及以前的小规模口径未自动支持，要求人工按所属期确认。"""

    def __init__(self, ref_date: date):
        super().__init__(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                f"小规模纳税人 {ref_date.isoformat()} 所属期早于 2023-01-01："
                "系统未自动支持 2022 年及以前口径，请按所属期政策人工确认后再处理。"
            )},
        )


def resolve_small_scale_vat_policy(ref_date: Optional[date] = None) -> SmallScaleVATPolicy:
    """返回所属期适用的小规模增值税政策；2022 及以前显式报错。"""
    ref = ref_date or date.today()
    if ref < SMALL_SCALE_VAT_POLICY_2023_2025.effective_from:
        raise SmallScaleVATPolicyUnsupportedError(ref)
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


def describe_small_scale_vat_policy(ref_date: Optional[date] = None) -> str:
    """生成所属期政策口径说明，供 MCP/会计指引复用。"""
    policy = resolve_small_scale_vat_policy(ref_date)
    threshold = f"{policy.quarterly_threshold:,.0f}"
    if policy.threshold_inclusive:
        boundary = f"季度销售额不超过 {threshold} 元（含本数）免征"
    else:
        boundary = f"季度销售额未达到 {threshold} 元免征；正好达到 {threshold} 元即全额计税"
    reduced = int(policy.reduced_rate * 100)
    standard = int(policy.standard_rate * 100)
    return (
        f"{policy.key}：{boundary}；3% 征收率减按 {reduced}%；"
        f"专票按交易选择减按 {reduced}% 或放弃减税按 {standard}%。"
        f"依据：{policy.legal_basis}"
    )

VAT_SMALL_SCALE_ANNUAL_THRESHOLD = PolicyFact(
    value=Decimal("5000000"),
    effective_from=date(2018, 5, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2018〕33 号",
    note="年应征增值税销售额 ≤500 万可认定为小规模纳税人"
)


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


# ═══════════════ 合法税率集合 ═══════════════

VAT_LEGAL_RATES: Dict[str, PolicyFact] = {
    "0.13": VAT_GENERAL_DEFAULT_RATE,
    "0.09": VAT_GENERAL_RATE_9,
    "0.06": VAT_GENERAL_RATE_6,
    "0.03": VAT_SMALL_SCALE_SYNDICATED_RATE,
    "0.01": VAT_SMALL_SCALE_REDUCED_RATE,
    "0": VAT_ZERO_RATE,
}


def get_legal_rate_values() -> set:
    """返回合法税率 Decimal 值集合（供 runtime_checks 使用）"""
    return {fact.value for fact in VAT_LEGAL_RATES.values()}


# ═══════════════ 时效守护 ═══════════════

class PolicyExpiredError(Exception):
    """政策已到期"""
    def __init__(self, fact_name: str, effective_to: date, ref_date: date):
        self.fact_name = fact_name
        self.effective_to = effective_to
        self.ref_date = ref_date
        super().__init__(
            f"政策 {fact_name} 已于 {effective_to} 到期，当前日期 {ref_date} 超出有效期。"
            f"请更新政策事实源或确认是否延续。"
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
    small_scale_threshold_inclusive: bool = False
    small_scale_legal_basis: str = ""
    small_scale_official_urls: tuple = ()


def load_vat_facts(ref_date: Optional[date] = None) -> VATFacts:
    """加载某一时点有效的增值税政策。

    小规模口径按所属期切换到 2023—2025 / 2026—2027 两套事实；
    2022 年及以前抛 SmallScaleVATPolicyUnsupportedError，2028 年起抛 PolicyExpiredError。
    """
    ref = ref_date or date.today()
    small_scale_policy = resolve_small_scale_vat_policy(ref)

    facts = [
        ("VAT_SMALL_SCALE_SYNDICATED_RATE", VAT_SMALL_SCALE_SYNDICATED_RATE),
        ("VAT_GENERAL_DEFAULT_RATE", VAT_GENERAL_DEFAULT_RATE),
    ]

    for name, fact in facts:
        if not fact.is_effective(ref):
            raise PolicyExpiredError(name, fact.effective_to, ref)

    effective_legal_rates = {
        str(k): v for k, v in VAT_LEGAL_RATES.items() if v.is_effective(ref)
    }

    return VATFacts(
        small_scale_syndicated_rate=VAT_SMALL_SCALE_SYNDICATED_RATE.value,
        small_scale_reduced_rate=small_scale_policy.reduced_rate,
        small_scale_quarterly_exemption=small_scale_policy.quarterly_threshold,
        general_default_rate=VAT_GENERAL_DEFAULT_RATE.value,
        legal_rates=effective_legal_rates,
        ref_date=ref,
        small_scale_policy_period=small_scale_policy.key,
        small_scale_threshold_inclusive=small_scale_policy.threshold_inclusive,
        small_scale_legal_basis=small_scale_policy.legal_basis,
        small_scale_official_urls=small_scale_policy.official_urls,
    )
