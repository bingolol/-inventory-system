"""层 4a：2027 版增值税及附加税费申报表行次定义（公告 2026 年第 24 号）

国家税务总局公告 2026 年第 24 号发布《增值税及附加税费申报表》，自 2027-01-01 起施行，
适用于**税款所属期在 2027-01-01 之后**的申报。本模块只做两件事：

1. 把新表的主表行次与公式落成常量与纯函数（行次编号、公式关系逐条对应附件2 填写说明）；
2. 提供「按税款所属期选表」的唯一入口 `resolve_form_version`。

新表相对旧表的结构差异（附件1 表样）：

- 主表每行分「一般项目本期数」「即征即退项目本期数」两列，0D01～0D03 的即征即退列不填；
- 一般纳税人与小规模纳税人共用同一套表（除附列资料（三）附加税费情况表仍分两版）；
- 主表行次编号从 `row_1`…`row_34` 改为 `0A00`…`0D03`。

**缺口处理**：本系统当前没有输入源的栏次（线上交易销售额、加计抵减额、简易计税应纳税额、
即征即退进项等）一律落 `FormFieldGap`，不写 0。0 是金额值不是空值（`docs/架构/单一真相源
原则.md` §2.9、护栏 G-40/G-54），写成 0 等于宣称「这笔业务发生了且金额为零」。

见 docs/设计/增值税新表/2027版申报表行次对照.md。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Optional

from utils import Q2

# 新表启用时点：税款所属期起始日 >= 该日即适用新表（公告第八条）
NEW_FORM_EFFECTIVE_DATE = date(2027, 1, 1)

# 申报表版本标识。旧版沿用 declaration_mapper 既有的 "2026"。
FORM_VERSION_2026 = "2026"
FORM_VERSION_2027 = "2027"


# ── 主表行次编号（附件1 主表工作表 r5～r23）─────────────────────────────

class MainFormRow:
    """主表行次编号。字符串常量而非 IntEnum：行次含字母（0A00/0B01），无法用整数枚举。"""

    TOTAL_SALES = "0A00"              # 全部销售额
    ONLINE_SALES = "0A00a"            # 其中：线上交易销售额
    OUTPUT_TAX = "0B01"               # 销项税额
    INPUT_TAX = "0B02"                # 进项税额
    PRIOR_CARRY_FORWARD = "0B03"      # 上期留抵税额
    INPUT_TAX_TRANSFER_OUT = "0B04"   # 进项税额转出
    DEDUCTIBLE_TOTAL = "0B05"         # 应抵扣税额合计
    ACTUAL_DEDUCTION = "0B06"         # 实际抵扣税额
    GENERAL_METHOD_TAX = "0B07"       # 按一般计税方法计算的应纳税额
    ENDING_CARRY_FORWARD = "0B08"     # 期末留抵税额
    ADDITIONAL_DEDUCTION = "0B09"     # 加计抵减额
    SIMPLIFIED_METHOD_TAX = "0B10"    # 按简易计税方法计算的应纳税额
    TAX_REDUCTION = "0B11"            # 应纳税额减征额
    TOTAL_TAX_PAYABLE = "0B20"        # 应纳税额合计
    PREPAID_OFFSET = "0C01"           # 本期抵减预缴税额
    SUPPLEMENT_OR_REFUND = "0C02"     # 本期应补（退）税额
    URBAN_CONSTRUCTION_TAX = "0D01"   # 城市维护建设税本期应补（退）税额
    EDUCATION_SURCHARGE = "0D02"      # 教育费附加本期应补（退）费额
    LOCAL_EDUCATION_SURCHARGE = "0D03"  # 地方教育附加本期应补（退）费额


#: 主表全部行次（按表样自上而下顺序）
MAIN_FORM_ROWS: tuple[str, ...] = (
    MainFormRow.TOTAL_SALES,
    MainFormRow.ONLINE_SALES,
    MainFormRow.OUTPUT_TAX,
    MainFormRow.INPUT_TAX,
    MainFormRow.PRIOR_CARRY_FORWARD,
    MainFormRow.INPUT_TAX_TRANSFER_OUT,
    MainFormRow.DEDUCTIBLE_TOTAL,
    MainFormRow.ACTUAL_DEDUCTION,
    MainFormRow.GENERAL_METHOD_TAX,
    MainFormRow.ENDING_CARRY_FORWARD,
    MainFormRow.ADDITIONAL_DEDUCTION,
    MainFormRow.SIMPLIFIED_METHOD_TAX,
    MainFormRow.TAX_REDUCTION,
    MainFormRow.TOTAL_TAX_PAYABLE,
    MainFormRow.PREPAID_OFFSET,
    MainFormRow.SUPPLEMENT_OR_REFUND,
    MainFormRow.URBAN_CONSTRUCTION_TAX,
    MainFormRow.EDUCATION_SURCHARGE,
    MainFormRow.LOCAL_EDUCATION_SURCHARGE,
)

#: 附加税费三行没有「即征即退项目本期数」列（表样填「——」）
SURCHARGE_ROWS: tuple[str, ...] = (
    MainFormRow.URBAN_CONSTRUCTION_TAX,
    MainFormRow.EDUCATION_SURCHARGE,
    MainFormRow.LOCAL_EDUCATION_SURCHARGE,
)

#: 主表两列口径
COLUMN_GENERAL = "general"          # 一般项目本期数
COLUMN_IMMEDIATE_REFUND = "immediate_refund"  # 即征即退项目本期数


# ── 缺口表示 ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class FormFieldGap:
    """某栏次本系统没有输入源：显式缺口，不是 0。

    Attributes:
        row: 行次编号（如 "0B09"）
        column: 列口径（general / immediate_refund）
        reason: 为什么没有数据源（给人看的中文说明）
    """

    row: str
    column: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {"row": self.row, "column": self.column, "reason": self.reason}


#: 本系统没有输入源、必须落缺口的栏次 → 原因。键是 (行次, 列口径)。
#:
#: 这些栏次在旧表里被写成恒 0（declaration_mapper.py 的 row_21/row_22 等），
#: 新表实现不得照抄：0 会让用户以为「申报了 0 元」。
KNOWN_GAPS: dict[tuple[str, str], str] = {
    (MainFormRow.ONLINE_SALES, COLUMN_GENERAL):
        "本账套未采集销售渠道，无法区分是否通过互联网平台成交",
    (MainFormRow.ADDITIONAL_DEDUCTION, COLUMN_GENERAL):
        "本账套无加计抵减业务事实（附列资料（二）附1 未采集）",
    (MainFormRow.SIMPLIFIED_METHOD_TAX, COLUMN_GENERAL):
        "本账套无一般纳税人简易计税项目事实（附列资料（一）附3 未采集）",
    (MainFormRow.INPUT_TAX, COLUMN_IMMEDIATE_REFUND):
        "本账套无即征即退业务事实，无法拆分即征即退项目进项（附列资料（二）2C01）",
    (MainFormRow.INPUT_TAX_TRANSFER_OUT, COLUMN_IMMEDIATE_REFUND):
        "本账套无即征即退业务事实，无法拆分即征即退项目进项转出（附列资料（二）2C02）",
}


def gap_for(row: str, column: str) -> Optional[FormFieldGap]:
    """该栏次是否有已知缺口；无缺口返回 None。"""
    reason = KNOWN_GAPS.get((row, column))
    if reason is None:
        return None
    return FormFieldGap(row=row, column=column, reason=reason)


# ── 主表计算结果 ───────────────────────────────────────────────────

@dataclass(frozen=True)
class MainFormColumn:
    """主表一列（一般项目 或 即征即退项目）的数值。

    `values` 只放**有事实依据**的行次；缺口行次进 `gaps`，两者不重叠。
    读取方必须显式处理 gaps——查 `values` 得到 None 不等于 0。
    """

    values: dict[str, Decimal] = field(default_factory=dict)
    gaps: tuple[FormFieldGap, ...] = ()

    def get(self, row: str) -> Optional[Decimal]:
        """取行次金额；缺口行次返回 None（**不是 0**）。"""
        return self.values.get(row)


@dataclass(frozen=True)
class MainForm2027:
    """2027 版主表计算结果。"""

    form_version: str
    general: MainFormColumn
    immediate_refund: MainFormColumn

    def column(self, column: str) -> MainFormColumn:
        if column == COLUMN_GENERAL:
            return self.general
        if column == COLUMN_IMMEDIATE_REFUND:
            return self.immediate_refund
        raise ValueError(f"未知列口径: {column!r}（只接受 general / immediate_refund）")


# ── 公式（附件2 第五节原文）─────────────────────────────────────────

def compute_deductible_total(input_tax: Decimal, prior_carry_forward: Decimal,
                             input_tax_transfer_out: Decimal) -> Decimal:
    """0B05 应抵扣税额合计 = 0B02 + 0B03 - 0B04。"""
    return (input_tax + prior_carry_forward - input_tax_transfer_out).quantize(
        Q2, rounding=ROUND_HALF_UP)


def compute_actual_deduction(deductible_total: Decimal, output_tax: Decimal) -> Decimal:
    """0B06 实际抵扣税额：如 0B05 < 0B01 则为 0B05，否则为 0B01。"""
    return (deductible_total if deductible_total < output_tax else output_tax).quantize(
        Q2, rounding=ROUND_HALF_UP)


def compute_general_method_tax(output_tax: Decimal, actual_deduction: Decimal) -> Decimal:
    """0B07 按一般计税方法计算的应纳税额 = 0B01 - 0B06。"""
    return (output_tax - actual_deduction).quantize(Q2, rounding=ROUND_HALF_UP)


def compute_ending_carry_forward(deductible_total: Decimal,
                                 actual_deduction: Decimal) -> Decimal:
    """0B08 期末留抵税额 = 0B05 - 0B06。"""
    return (deductible_total - actual_deduction).quantize(Q2, rounding=ROUND_HALF_UP)


def compute_total_tax_payable(general_method_tax: Decimal, additional_deduction: Decimal,
                              simplified_method_tax: Decimal,
                              tax_reduction: Decimal) -> Decimal:
    """0B20 应纳税额合计 = 0B07 - 0B09 + 0B10 - 0B11。"""
    return (general_method_tax - additional_deduction + simplified_method_tax
            - tax_reduction).quantize(Q2, rounding=ROUND_HALF_UP)


def compute_supplement_or_refund(total_tax_payable: Decimal,
                                 prepaid_offset: Decimal) -> Decimal:
    """0C02 本期应补（退）税额 = 0B20 - 0C01。"""
    return (total_tax_payable - prepaid_offset).quantize(Q2, rounding=ROUND_HALF_UP)


# ── 按属期选表（唯一入口）───────────────────────────────────────────

def resolve_form_version(period_start: date) -> str:
    """按税款所属期起始日选表版本。**这是选表的唯一入口**，调用方不要自己拼判断。

    公告第八条：本公告自 2027-01-01 起施行，税款所属期在 2027-01-01 之后的申报适用新表。

    简化说明：公告第六节对更正、注销、逾期补报规定「按该所属期当时是否已纳入试点 +
    是否在 2027 年后」选表。本系统不做试点，因此按所属期起始日单条件判断即可——
    2026 年及以前所属期一律旧表，2027-01-01 及以后一律新表。更正历史属期时传入的
    仍是**原所属期起始日**，自然落回旧表，与公告示例一致。

    Args:
        period_start: 税款所属期起始日（不是申报日期，不是今天）
    """
    if not isinstance(period_start, date):
        raise TypeError(f"period_start 必须是 date，收到 {type(period_start).__name__}")
    return FORM_VERSION_2027 if period_start >= NEW_FORM_EFFECTIVE_DATE else FORM_VERSION_2026


def uses_new_form(period_start: date) -> bool:
    """便捷判断：该属期是否适用新表。"""
    return resolve_form_version(period_start) == FORM_VERSION_2027
