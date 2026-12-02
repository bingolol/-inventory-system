"""层 4b：2027 版增值税申报表数据映射（#390）

把 `policy_engine.calculate_vat` 的结果 + 发票汇总事实，映射成 2027 版新表的
主表两列（一般项目 / 即征即退项目）与附列资料关键栏次。

**与 declaration_mapper.py 的分工**：那个模块是 2026 版旧表的行次映射（`row_1`…`row_34`），
且当前无调用方；本模块是 2027 版新表映射，由 `DeclareVATHandler` 在属期 ≥ 2027-01-01 时使用。

**核心纪律——缺口不是 0**：
本系统没有输入源的栏次一律落 `FormFieldGap`，绝不写 0。0 是金额值不是空值
（`docs/架构/单一真相源原则.md` §2.9、护栏 G-40/G-54），写 0 等于宣称「这笔业务
发生了且金额为零」，会误导用户以为自己申报了 0 元。

缺口分两类，都在 `GAP_REASONS` 里声明原因：

1. **本账套无此类业务**（即征即退、加计抵减、简易计税项目、线上交易渠道）——
   系统不采集这类事实，因此无法填报；
2. **新表新增栏次但系统未采集**（未开票负数的属期追溯）——有金额无追溯信息。

见 docs/设计/增值税新表/2027版申报表行次对照.md 第三节。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Optional

from policy.policy_engine import VATResult
from policy.vat_form_2027 import (
    COLUMN_GENERAL,
    COLUMN_IMMEDIATE_REFUND,
    FORM_VERSION_2027,
    FormFieldGap,
    MainFormColumn,
    MainFormRow,
    compute_actual_deduction,
    compute_deductible_total,
    compute_ending_carry_forward,
    compute_general_method_tax,
    compute_supplement_or_refund,
    compute_total_tax_payable,
    gap_for,
)
from utils import Q2


@dataclass(frozen=True)
class DeclarationFacts:
    """申报所需的全部事实（由调用方从发票汇总/政策计算取好，本模块不查库）。

    所有金额字段都是**已确定的数值**；没有事实的项由调用方显式传 None，
    本模块据此落缺口，而不是当成 0。
    """

    total_revenue: Decimal
    output_tax: Decimal
    input_tax: Decimal
    prior_carry_forward: Decimal
    input_tax_transfer_out: Optional[Decimal] = None
    # 未开票销售额（正数部分）；无票销售单汇总得来，有真实来源
    uninvoiced_revenue: Optional[Decimal] = None
    uninvoiced_tax: Optional[Decimal] = None
    # 已预缴税额（本期可抵减部分）
    prepaid_offset: Optional[Decimal] = None
    # 应纳税额减征额（小规模 1% 减按等）
    tax_reduction: Optional[Decimal] = None


def build_main_form(
    result: VATResult,
    facts: DeclarationFacts,
    *,
    period_start: date,
) -> dict[str, Any]:
    """构造 2027 版主表两列。

    Args:
        result: policy_engine.calculate_vat 输出
        facts: 申报事实
        period_start: 税款所属期起始日（用于标注 form_version 与断言选表一致）

    Returns:
        {"form_version": "2027", "general": {...}, "immediate_refund": {...},
         "gaps": [...]}
        每列是 {"values": {行次: 金额}, "gaps": [缺口]}。
    """
    from policy.vat_form_2027 import resolve_form_version

    version = resolve_form_version(period_start)
    if version != FORM_VERSION_2027:
        raise ValueError(
            f"build_main_form 只用于 2027 版新表，该属期（起始 {period_start}）"
            f"适用版本 {version}；请走 2026 版路径"
        )

    general = _build_general_column(result, facts)
    immediate = _build_immediate_refund_column(result, facts)

    all_gaps = list(general.gaps) + list(immediate.gaps)
    return {
        "form_version": version,
        "general": {
            "values": {k: float(v) for k, v in general.values.items()},
            "gaps": [g.as_dict() for g in general.gaps],
        },
        "immediate_refund": {
            "values": {k: float(v) for k, v in immediate.values.items()},
            "gaps": [g.as_dict() for g in immediate.gaps],
        },
        "gaps": [g.as_dict() for g in all_gaps],
    }


def _build_general_column(result: VATResult, facts: DeclarationFacts) -> MainFormColumn:
    """一般项目本期数。"""
    values: dict[str, Decimal] = {}
    gaps: list[FormFieldGap] = []

    def put(row: str, amount: Decimal) -> None:
        values[row] = amount.quantize(Q2, rounding=ROUND_HALF_UP)

    def gap(row: str) -> None:
        g = gap_for(row, COLUMN_GENERAL)
        if g is not None:
            gaps.append(g)

    # 0A00 全部销售额：有发票汇总依据
    put(MainFormRow.TOTAL_SALES, facts.total_revenue)

    # 0A00a 线上交易销售额：本系统不采集销售渠道 → 缺口
    gap(MainFormRow.ONLINE_SALES)

    # 0B01 销项税额：发票票面税额合计
    put(MainFormRow.OUTPUT_TAX, facts.output_tax)

    # 0B02 进项税额：已认证专票税额
    put(MainFormRow.INPUT_TAX, facts.input_tax)

    # 0B03 上期留抵税额
    put(MainFormRow.PRIOR_CARRY_FORWARD, facts.prior_carry_forward)

    # 0B04 进项税额转出：本系统无进项转出业务事实 → 缺口（不写 0）
    if facts.input_tax_transfer_out is not None:
        put(MainFormRow.INPUT_TAX_TRANSFER_OUT, facts.input_tax_transfer_out)
    else:
        gaps.append(FormFieldGap(
            row=MainFormRow.INPUT_TAX_TRANSFER_OUT,
            column=COLUMN_GENERAL,
            reason="本账套无进项税额转出业务事实（无转出凭证来源）",
        ))

    # 0B05/0B06/0B07/0B08 由公式算。
    #
    # 进项转出未提供时是**缺口**（上面已登记），但公式仍要算：本账套没有转出业务，
    # 公式按 0 参与是正确的——这不是「缺值猜 0」，而是「本账套确实没有这笔转出」。
    # 显式写出来（不用 `or 0`），让读代码的人看见这个判断，而不是被隐式兜底盖住。
    if facts.input_tax_transfer_out is not None:
        transfer_out = facts.input_tax_transfer_out
    else:
        transfer_out = Decimal("0")
    deductible_total = compute_deductible_total(
        facts.input_tax, facts.prior_carry_forward, transfer_out)
    actual_deduction = compute_actual_deduction(deductible_total, facts.output_tax)
    general_tax = compute_general_method_tax(facts.output_tax, actual_deduction)
    ending_carry = compute_ending_carry_forward(deductible_total, actual_deduction)

    put(MainFormRow.DEDUCTIBLE_TOTAL, deductible_total)
    put(MainFormRow.ACTUAL_DEDUCTION, actual_deduction)
    put(MainFormRow.GENERAL_METHOD_TAX, general_tax)
    put(MainFormRow.ENDING_CARRY_FORWARD, ending_carry)

    # 0B09 加计抵减额：本系统无加计抵减业务 → 缺口
    gap(MainFormRow.ADDITIONAL_DEDUCTION)

    # 0B10 简易计税应纳税额：小规模本身按征收率计税，走 0B01/0B07 口径；
    # 一般纳税人的简易计税项目本系统不采集 → 缺口
    gap(MainFormRow.SIMPLIFIED_METHOD_TAX)

    # 0B11 应纳税额减征额：有事实就填，没有就按 0 处理？不行——见下
    if facts.tax_reduction is not None:
        put(MainFormRow.TAX_REDUCTION, facts.tax_reduction)
        tax_reduction = facts.tax_reduction
    else:
        gaps.append(FormFieldGap(
            row=MainFormRow.TAX_REDUCTION,
            column=COLUMN_GENERAL,
            reason="本账套无应纳税额减征事实（减征须有政策依据与减免性质代码）",
        ))
        tax_reduction = Decimal("0")

    # 0B20 应纳税额合计 = 0B07 - 0B09 + 0B10 - 0B11
    #
    # 0B09（加计抵减额）与 0B10（简易计税应纳税额）在本账套是**缺口**，对外必须报缺口；
    # 但公式不能因为缺口就算不出来。处理方式：公式按「本账套确实没有这两类业务」
    # 取 0 参与，同时把这两个缺口随列一起返回（gaps），让读侧知道 0B20 的构成里
    # 有两项是按「无此业务」处理的——这不是静默抹平，缺口在返回值里可见。
    #
    # 判据：若将来本账套开始有加计抵减/简易计税业务，必须补采集事实并改这里，
    # 否则 0B20 会少算。KNOWN_GAPS 的 reason 已写明「本账套无...业务事实」。
    total = compute_total_tax_payable(
        general_tax, Decimal("0"), Decimal("0"), tax_reduction)
    put(MainFormRow.TOTAL_TAX_PAYABLE, total)

    # 0C01 本期抵减预缴税额
    if facts.prepaid_offset is not None:
        put(MainFormRow.PREPAID_OFFSET, facts.prepaid_offset)
        prepaid = facts.prepaid_offset
    else:
        gaps.append(FormFieldGap(
            row=MainFormRow.PREPAID_OFFSET,
            column=COLUMN_GENERAL,
            reason="本属期无预缴税额记录",
        ))
        prepaid = Decimal("0")

    # 0C02 本期应补（退）税额
    put(MainFormRow.SUPPLEMENT_OR_REFUND,
        compute_supplement_or_refund(total, prepaid))

    return MainFormColumn(values=values, gaps=tuple(gaps))


def _build_immediate_refund_column(result: VATResult,
                                   facts: DeclarationFacts) -> MainFormColumn:
    """即征即退项目本期数。

    本系统没有即征即退业务事实：无法把销项、进项、进项转出拆出即征即退部分。
    整列落缺口，不写 0——写 0 会让用户以为「本属期即征即退项目申报了 0 元」。
    """
    gaps = [
        gap_for(MainFormRow.INPUT_TAX, COLUMN_IMMEDIATE_REFUND),
        gap_for(MainFormRow.INPUT_TAX_TRANSFER_OUT, COLUMN_IMMEDIATE_REFUND),
    ]
    # 其余即征即退行次同样无事实来源
    for row in (MainFormRow.TOTAL_SALES, MainFormRow.OUTPUT_TAX,
                MainFormRow.PRIOR_CARRY_FORWARD, MainFormRow.DEDUCTIBLE_TOTAL,
                MainFormRow.ACTUAL_DEDUCTION, MainFormRow.GENERAL_METHOD_TAX,
                MainFormRow.ENDING_CARRY_FORWARD, MainFormRow.ADDITIONAL_DEDUCTION,
                MainFormRow.SIMPLIFIED_METHOD_TAX, MainFormRow.TAX_REDUCTION,
                MainFormRow.TOTAL_TAX_PAYABLE, MainFormRow.PREPAID_OFFSET,
                MainFormRow.SUPPLEMENT_OR_REFUND):
        gaps.append(FormFieldGap(
            row=row,
            column=COLUMN_IMMEDIATE_REFUND,
            reason="本账套无即征即退业务事实，无法拆分即征即退项目口径",
        ))
    # 去重（0B02/0B04 已在 KNOWN_GAPS 里声明过原因，优先用专门原因）
    seen: set[tuple[str, str]] = set()
    unique: list[FormFieldGap] = []
    for g in gaps:
        key = (g.row, g.column)
        if key in seen:
            continue
        seen.add(key)
        unique.append(g)
    return MainFormColumn(values={}, gaps=tuple(unique))
