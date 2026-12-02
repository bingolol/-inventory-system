"""政策引擎 — 五层架构根治税率散落

层 1：政策事实源（vat_facts / income_tax_facts / surcharge_facts）
层 2：主体画像（entity_profile）
层 3：政策引擎（policy_engine）
层 4：申报表映射器（declaration_mapper）
层 5：守护层（lineage_lint + test）

所有税率/门槛/减免规则从 policy/ 导入，禁止业务代码硬编码 Decimal("0.13") 等字面量。

包级名字按需解析（PEP 562，#206）：models.py 第 8 行 `from policy.defaults import ...`
会先执行本文件，那一刻一个模型类都还没定义。急切 re-export entity_profile 会连带
policy_engine / declaration_mapper 在这里一起跑，entity_profile 顶层就取不到 Account，
血缘声明只能退回字符串写法。子模块直接导入（`from policy.vat_facts import ...`）不受
影响；`from policy import 子模块名`（如 business_date）走标准的子模块回退。
"""
from __future__ import annotations

import importlib
from typing import Any

#: 包级 re-export 的名字 → 所属子模块（内容与改惰性导出前完全一致）
_LAZY_EXPORTS: dict[str, tuple[str, ...]] = {
    "vat_facts": (
        "VAT_SMALL_SCALE_SYNDICATED_RATE",
        "VAT_SMALL_SCALE_REDUCED_RATE",
        "VAT_SMALL_SCALE_REDUCED_RATE_2023_2025",
        "VAT_SMALL_SCALE_REDUCED_RATE_2026_2027",
        "VAT_GENERAL_DEFAULT_RATE",
        "VAT_LEGAL_RATES",
        "SmallScaleVATPolicy",
        "SMALL_SCALE_VAT_POLICY_2023_2025",
        "SMALL_SCALE_VAT_POLICY_2026_2027",
        "validate_small_scale_invoice_rate",
        "resolve_small_scale_vat_policy",
        "is_small_scale_at_or_above_threshold",
        "describe_small_scale_vat_policy",
        "load_vat_facts",
        "get_legal_rate_values",
        "PolicyExpiredError",
    ),
    "income_tax_facts": (
        "INCOME_TAX_STATUTORY_RATE",
        "INCOME_TAX_SMALL_MICRO_DEDUCTION_RATE",
        "INCOME_TAX_SMALL_MICRO_EFFECTIVE_RATE",
        "INCOME_TAX_SMALL_MICRO_THRESHOLD",
        "load_income_tax_facts",
    ),
    "entity_profile": (
        "EntityProfile",
        "build_profile",
        "resolve_taxpayer_type_by_date",
        "refine_small_micro",
    ),
    "policy_engine": (
        "PolicyEngine",
        "calculate_vat",
        "calculate_income_tax",
        "VATResult",
        "IncomeTaxResult",
    ),
    "surcharge_facts": (
        "URBAN_CONSTRUCTION_TAX_RATE_CITY",
        "URBAN_CONSTRUCTION_TAX_RATE_COUNTY",
        "URBAN_CONSTRUCTION_TAX_RATE_OTHER",
        "EDUCATION_SURCHARGE_RATE",
        "LOCAL_EDUCATION_SURCHARGE_RATE",
        "EDU_SURCHARGE_QUARTERLY_EXEMPTION",
        "is_edu_surcharge_exempt",
        "SURCHARGE_HALVING_FACTOR",
        "urban_construction_rate_fact",
        "load_surcharge_facts",
        "SurchargeEffectiveRates",
        "effective_rates",
    ),
    "declaration_mapper": (
        "map_vat_to_main_form",
        "map_income_tax_to_prepayment_form",
    ),
    "vat_form_2027": (
        "NEW_FORM_EFFECTIVE_DATE",
        "FORM_VERSION_2026",
        "FORM_VERSION_2027",
        "COLUMN_GENERAL",
        "COLUMN_IMMEDIATE_REFUND",
        "MainFormRow",
        "MAIN_FORM_ROWS",
        "SURCHARGE_ROWS",
        "FormFieldGap",
        "KNOWN_GAPS",
        "gap_for",
        "MainFormColumn",
        "MainForm2027",
        "resolve_form_version",
        "uses_new_form",
        "compute_deductible_total",
        "compute_actual_deduction",
        "compute_general_method_tax",
        "compute_ending_carry_forward",
        "compute_total_tax_payable",
        "compute_supplement_or_refund",
    ),
}

_NAME_TO_SUBMODULE = {name: submodule
                      for submodule, names in _LAZY_EXPORTS.items() for name in names}

__all__ = tuple(sorted(_NAME_TO_SUBMODULE))


def __getattr__(name: str) -> Any:
    """首次访问才导入所属子模块，并把结果缓存到模块命名空间。"""
    submodule = _NAME_TO_SUBMODULE.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"policy.{submodule}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_NAME_TO_SUBMODULE))
