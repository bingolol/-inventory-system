"""层 1：附加税（城建税 / 教育费附加 / 地方教育附加）政策事实源 — 唯一真相源

所有附加税税率/减征规则集中于此。每个常量带生效起止日期 + 法规文号。
业务代码不得硬编码 Decimal("0.07") / Decimal("0.12") 等字面量。
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from enums import UrbanTaxRateTier, VatFilingCycle
from errors import BusinessError, ErrorCode
from policy.vat_facts import PolicyFact, PolicyExpiredError


# ═══════════════ 城建税 ═══════════════

URBAN_CONSTRUCTION_TAX_RATE_CITY = PolicyFact(
    value=Decimal("0.07"),
    effective_from=date(2021, 9, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="《城市维护建设税法》第四条第一档",
    note="市区城建税率 7%"
)

URBAN_CONSTRUCTION_TAX_RATE_COUNTY = PolicyFact(
    value=Decimal("0.05"),
    effective_from=date(2021, 9, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="《城市维护建设税法》第四条第二档",
    note="县城、建制镇城建税率 5%"
)

URBAN_CONSTRUCTION_TAX_RATE_OTHER = PolicyFact(
    value=Decimal("0.01"),
    effective_from=date(2021, 9, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="《城市维护建设税法》第四条第三档",
    note="其他地区城建税率 1%"
)


# ═══════════════ 教育费附加 ═══════════════

EDUCATION_SURCHARGE_RATE = PolicyFact(
    value=Decimal("0.03"),
    effective_from=date(1986, 7, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="《征收教育费附加暂行规定》第三条",
    note="教育费附加 3%"
)


# ═══════════════ 地方教育附加 ═══════════════

LOCAL_EDUCATION_SURCHARGE_RATE = PolicyFact(
    value=Decimal("0.02"),
    effective_from=date(2011, 1, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2010〕103 号 / 财税〔2011〕13 号",
    note="地方教育附加 2%"
)


# ═══════════════ 教育费附加/地方教育附加免征 ═══════════════

EDU_SURCHARGE_QUARTERLY_EXEMPTION = PolicyFact(
    value=Decimal("300000"),
    effective_from=date(2016, 2, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2016〕12 号",
    note="季度销售额不超过 30 万元（含本数）的缴纳义务人免征教育费附加、地方教育附加；与增值税起征点不是同一规则"
)


EDU_SURCHARGE_MONTHLY_EXEMPTION = PolicyFact(
    value=Decimal("100000"),
    effective_from=date(2016, 2, 1),
    effective_to=date(2099, 12, 31),
    legal_basis="财税〔2016〕12 号",
    note="按月纳税：月销售额或营业额不超过10万元（含本数）免征教育费附加、地方教育附加",
)


def edu_surcharge_threshold(filing_cycle: str = VatFilingCycle.QUARTERLY) -> Decimal:
    if filing_cycle == VatFilingCycle.MONTHLY:
        return EDU_SURCHARGE_MONTHLY_EXEMPTION.value
    if filing_cycle == VatFilingCycle.QUARTERLY:
        return EDU_SURCHARGE_QUARTERLY_EXEMPTION.value
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "无效附加税申报周期"})


def is_edu_surcharge_exempt(quarterly_sales: Decimal,
                            filing_cycle: str = VatFilingCycle.QUARTERLY) -> bool:
    """财税〔2016〕12号：教育费附加门槛始终含本数，与VAT起征点不同。"""
    return Decimal(str(quarterly_sales)) <= edu_surcharge_threshold(filing_cycle)


# ═══════════════ 六税两费减半 ═══════════════

SURCHARGE_HALVING_FACTOR = PolicyFact(
    value=Decimal("0.5"),
    effective_from=date(2022, 1, 1),
    effective_to=date(2027, 12, 31),
    legal_basis="财政部 税务总局公告 2022 年第 10 号 / 财政部 税务总局公告 2023 年第 18 号（延期）",
    note="六税两费减半征收，小型微利企业/个体工商户/小规模纳税人适用，2027 年底前有效"
)


# ═══════════════ 档次 → 税率（全树唯一映射）═══════════════

URBAN_CONSTRUCTION_TAX_RATE_BY_TIER = {
    UrbanTaxRateTier.CITY: URBAN_CONSTRUCTION_TAX_RATE_CITY,
    UrbanTaxRateTier.COUNTY: URBAN_CONSTRUCTION_TAX_RATE_COUNTY,
    UrbanTaxRateTier.OTHER: URBAN_CONSTRUCTION_TAX_RATE_OTHER,
}


def urban_construction_rate_fact(tier: str) -> PolicyFact:
    """账本城建税档次 → 税率事实；全树只有这一处做 tier→税率 映射。

    档次缺失或非法直接报错，不按市区 7% 现算兜底。
    """
    fact = URBAN_CONSTRUCTION_TAX_RATE_BY_TIER.get(tier)
    if fact is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "Account.urban_tax_rate_tier_l3", "value": tier},
        )
    return fact


@dataclass(frozen=True)
class SurchargeFacts:
    """某一时点的有效附加税政策快照"""
    urban_construction_tax_rate: Decimal
    education_surcharge_rate: Decimal
    local_education_surcharge_rate: Decimal
    total_rate: Decimal
    halving_factor: Optional[Decimal]
    ref_date: date
    # True = 调用方没给属期，ref_date 是「按今天」取的（§2.9 禁止的回落形态，
    # 保留只为 #196 的参考计算用途；真实计算必须显式传属期）
    ref_date_assumed: bool = False


def load_surcharge_facts(
    ref_date: Optional[date] = None,
    *,
    urban_tier: str,
) -> SurchargeFacts:
    """加载某一时点有效的附加税政策。

    Args:
        ref_date: 参考日期（所属期）。**真实计算必须传**——附加税按属期切档，
                  拿当前日期套历史属期会取到错误档位（§2.9 禁止 now()/today() 回退）。
                  不传时按今天取，并把 ref_date_assumed 标记为 True，让「按今天算的」
                  可被上层与报表识别出来（#196 的参考计算用途保留，但不静默）。
        urban_tier: 账本城建税档次（city / county / other），来自 Account 配置。
                    必填；缺值或非法直接报错，不默认市区 7%。
    """
    ref_date_assumed = ref_date is None
    ref = ref_date or date.today()
    urban_fact = urban_construction_rate_fact(urban_tier)

    facts = [
        ("URBAN_CONSTRUCTION_TAX_RATE", urban_fact),
        ("EDUCATION_SURCHARGE_RATE", EDUCATION_SURCHARGE_RATE),
        ("LOCAL_EDUCATION_SURCHARGE_RATE", LOCAL_EDUCATION_SURCHARGE_RATE),
    ]

    for name, fact in facts:
        if not fact.is_effective(ref):
            raise PolicyExpiredError(name, fact.effective_to, ref)

    halving = SURCHARGE_HALVING_FACTOR if SURCHARGE_HALVING_FACTOR.is_effective(ref) else None

    total = urban_fact.value + EDUCATION_SURCHARGE_RATE.value + LOCAL_EDUCATION_SURCHARGE_RATE.value

    return SurchargeFacts(
        urban_construction_tax_rate=urban_fact.value,
        education_surcharge_rate=EDUCATION_SURCHARGE_RATE.value,
        local_education_surcharge_rate=LOCAL_EDUCATION_SURCHARGE_RATE.value,
        total_rate=total,
        halving_factor=halving.value if halving else None,
        ref_date=ref,
        ref_date_assumed=ref_date_assumed,
    )


@dataclass(frozen=True)
class SurchargeEffectiveRates:
    """减半征收后的实际执行税率（六税两费优惠已并入）。"""
    total: Decimal
    urban_construction_tax: Decimal
    education_surcharge: Decimal
    local_education_surcharge: Decimal


def effective_rates(facts: SurchargeFacts, *, halved: bool) -> SurchargeEffectiveRates:
    """政策税率 → 实际执行税率，全树唯一口径。

    halved=True 但当前参考日已无有效减半因子时报 PolicyExpiredError，不按全额征后谎称已减半，
    也不回落成某个默认系数；政策取档口径变化只改这里，读侧不得自带 `rate * halving` 副本。
    """
    if not halved:
        factor = Decimal("1")
    elif facts.halving_factor is None:
        raise PolicyExpiredError("SURCHARGE_HALVING_FACTOR",
                                 SURCHARGE_HALVING_FACTOR.effective_to, facts.ref_date)
    else:
        factor = facts.halving_factor
    return SurchargeEffectiveRates(
        total=facts.total_rate * factor,
        urban_construction_tax=facts.urban_construction_tax_rate * factor,
        education_surcharge=facts.education_surcharge_rate * factor,
        local_education_surcharge=facts.local_education_surcharge_rate * factor,
    )
