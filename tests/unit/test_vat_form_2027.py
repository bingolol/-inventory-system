"""2027 版增值税申报表行次定义与选表（#389）

依据：国家税务总局公告 2026 年第 24 号（2027-01-01 施行）。
附件2 填写说明原文见 docs/设计/增值税新表/填写说明全文.txt。

本文件钉住四件事：

1. 主表行次编号与附件1 表样一致（0A00…0D03，含 0A00a/0B20 这类非顺序编号）；
2. 主表公式逐条对照附件2 第五节原文；
3. 选表按税款所属期起始日，边界精确到 2027-01-01；
4. 无输入源的栏次落显式缺口，**不是 0**（0 是金额值不是空值）。

运行：pytest tests/unit/test_vat_form_2027.py -v
"""
from datetime import date
from decimal import Decimal

import pytest

from policy.vat_form_2027 import (
    COLUMN_GENERAL,
    COLUMN_IMMEDIATE_REFUND,
    FORM_VERSION_2026,
    FORM_VERSION_2027,
    KNOWN_GAPS,
    MAIN_FORM_ROWS,
    NEW_FORM_EFFECTIVE_DATE,
    SURCHARGE_ROWS,
    MainFormColumn,
    MainFormRow,
    compute_actual_deduction,
    compute_deductible_total,
    compute_ending_carry_forward,
    compute_general_method_tax,
    compute_supplement_or_refund,
    compute_total_tax_payable,
    gap_for,
    resolve_form_version,
    uses_new_form,
)


# ── 1. 行次编号 ────────────────────────────────────────────────────

def test_主表行次与表样一致():
    """附件1 主表工作表 r5～r23 的行次编号，顺序自上而下。"""
    assert MAIN_FORM_ROWS == (
        "0A00", "0A00a",
        "0B01", "0B02", "0B03", "0B04", "0B05", "0B06", "0B07", "0B08",
        "0B09", "0B10", "0B11", "0B20",
        "0C01", "0C02",
        "0D01", "0D02", "0D03",
    )


def test_行次编号没有重复():
    assert len(set(MAIN_FORM_ROWS)) == len(MAIN_FORM_ROWS)


def test_附加税费三行单列():
    """0D01～0D03 的即征即退列在表样里填「——」，所以单独成组。"""
    assert SURCHARGE_ROWS == ("0D01", "0D02", "0D03")
    assert set(SURCHARGE_ROWS).issubset(set(MAIN_FORM_ROWS))


def test_行次常量与列表一致():
    """常量类里的值必须都在 MAIN_FORM_ROWS 里，防止加了常量忘了进列表。"""
    declared = {value for name, value in vars(MainFormRow).items()
                if not name.startswith("_") and isinstance(value, str)}
    assert declared == set(MAIN_FORM_ROWS)


# ── 2. 主表公式（附件2 第五节原文）────────────────────────────────────

def test_0B05应抵扣税额合计():
    """附件2：「第0B05行"应抵扣税额合计"：按表中所列公式计算填写」，表内公式 0B05=0B02+0B03-0B04。"""
    assert compute_deductible_total(
        input_tax=Decimal("1000.00"),
        prior_carry_forward=Decimal("200.00"),
        input_tax_transfer_out=Decimal("50.00"),
    ) == Decimal("1150.00")


def test_0B06实际抵扣税额取孰小():
    """附件2：「第0B06行"实际抵扣税额":按表中所列公式计算填写」，表内 0B06(如0B05<0B01,则为0B05，否则为0B01）。"""
    # 留抵大于销项：只抵到销项为止
    assert compute_actual_deduction(
        deductible_total=Decimal("1500.00"), output_tax=Decimal("1000.00")
    ) == Decimal("1000.00")
    # 留抵小于销项：全额抵扣
    assert compute_actual_deduction(
        deductible_total=Decimal("800.00"), output_tax=Decimal("1000.00")
    ) == Decimal("800.00")
    # 相等：取该值（两种写法同值，钉住不出现负零或额外进位）
    assert compute_actual_deduction(
        deductible_total=Decimal("1000.00"), output_tax=Decimal("1000.00")
    ) == Decimal("1000.00")


def test_0B07一般计税应纳税额():
    """表内公式 0B07=0B01-0B06。"""
    assert compute_general_method_tax(
        output_tax=Decimal("1000.00"), actual_deduction=Decimal("800.00")
    ) == Decimal("200.00")


def test_0B08期末留抵税额():
    """表内公式 0B08=0B05-0B06。"""
    assert compute_ending_carry_forward(
        deductible_total=Decimal("1500.00"), actual_deduction=Decimal("1000.00")
    ) == Decimal("500.00")


def test_0B20应纳税额合计():
    """表内公式 0B20=0B07-0B09+0B10-0B11。"""
    assert compute_total_tax_payable(
        general_method_tax=Decimal("1000.00"),
        additional_deduction=Decimal("100.00"),
        simplified_method_tax=Decimal("50.00"),
        tax_reduction=Decimal("30.00"),
    ) == Decimal("920.00")


def test_0C02本期应补退税额():
    """表内公式 0C02=0B20-0C01。"""
    assert compute_supplement_or_refund(
        total_tax_payable=Decimal("920.00"), prepaid_offset=Decimal("200.00")
    ) == Decimal("720.00")


def test_公式结果两位小数():
    """金额池口径 Q2（0.01，ROUND_HALF_UP），与 utils.price 一致。"""
    result = compute_deductible_total(
        input_tax=Decimal("0.005"),
        prior_carry_forward=Decimal("0"),
        input_tax_transfer_out=Decimal("0"),
    )
    assert result == Decimal("0.01"), "0.005 应进位到 0.01（ROUND_HALF_UP）"
    assert result.as_tuple().exponent == -2


# ── 3. 按属期选表 ──────────────────────────────────────────────────

def test_新表启用日边界():
    """公告第八条：税款所属期在 2027-01-01 之后适用新表。边界精确到日。"""
    assert NEW_FORM_EFFECTIVE_DATE == date(2027, 1, 1)
    assert resolve_form_version(date(2026, 12, 31)) == FORM_VERSION_2026
    assert resolve_form_version(date(2027, 1, 1)) == FORM_VERSION_2027
    assert resolve_form_version(date(2027, 1, 2)) == FORM_VERSION_2027


@pytest.mark.parametrize("period_start,expected", [
    # 2026 年各季度起始日 → 旧表
    (date(2026, 1, 1), FORM_VERSION_2026),
    (date(2026, 4, 1), FORM_VERSION_2026),
    (date(2026, 7, 1), FORM_VERSION_2026),
    (date(2026, 10, 1), FORM_VERSION_2026),   # 2026-Q4 跨年到 12-31，仍是旧表
    (date(2026, 12, 1), FORM_VERSION_2026),
    # 2027 年起 → 新表
    (date(2027, 1, 1), FORM_VERSION_2027),
    (date(2027, 4, 1), FORM_VERSION_2027),
    (date(2027, 10, 1), FORM_VERSION_2027),
    (date(2028, 1, 1), FORM_VERSION_2027),
])
def test_季度起始日选表(period_start, expected):
    assert resolve_form_version(period_start) == expected


def test_更正历史属期仍用旧表():
    """公告第六节例（一）：2027 年更正 2026 年属期，因该属期未纳入新表，应使用旧表。

    本系统的做法：选表只看**原所属期起始日**，不看更正操作发生在哪天。
    """
    # 2027-06 去更正 2026-09 所属期：传入的仍是 2026-09 的起始日
    assert resolve_form_version(date(2026, 9, 1)) == FORM_VERSION_2026


def test_uses_new_form便捷判断():
    assert uses_new_form(date(2026, 12, 1)) is False
    assert uses_new_form(date(2027, 1, 1)) is True


def test_选表拒绝非日期入参():
    """防止调用方传字符串或 datetime 冒充日期，静默落错版本。"""
    with pytest.raises(TypeError, match="period_start 必须是 date"):
        resolve_form_version("2027-01-01")


# ── 4. 缺口不是 0 ──────────────────────────────────────────────────

def test_缺口栏次返回显式缺口():
    """0B09 加计抵减额本系统无业务事实，必须是缺口而不是 0。"""
    gap = gap_for(MainFormRow.ADDITIONAL_DEDUCTION, COLUMN_GENERAL)
    assert gap is not None
    assert gap.row == "0B09"
    assert "加计抵减" in gap.reason
    assert gap.as_dict() == {
        "row": "0B09",
        "column": COLUMN_GENERAL,
        "reason": gap.reason,
    }


def test_所有已知缺口都带非空原因():
    """缺口必须能向用户解释「为什么这栏是空的」，空原因等于没说。"""
    for (row, column), reason in KNOWN_GAPS.items():
        assert row in MAIN_FORM_ROWS, f"{row} 不是主表行次"
        assert column in (COLUMN_GENERAL, COLUMN_IMMEDIATE_REFUND)
        assert reason.strip(), f"{row}/{column} 缺口缺少原因说明"


def test_即征即退列缺口():
    """本系统无即征即退业务，进项与进项转出的即征即退列都是缺口。"""
    assert gap_for(MainFormRow.INPUT_TAX, COLUMN_IMMEDIATE_REFUND) is not None
    assert gap_for(MainFormRow.INPUT_TAX_TRANSFER_OUT, COLUMN_IMMEDIATE_REFUND) is not None


def test_有事实的栏次不是缺口():
    """销项税额本系统有发票汇总依据，不应被误标成缺口。"""
    assert gap_for(MainFormRow.OUTPUT_TAX, COLUMN_GENERAL) is None
    assert gap_for(MainFormRow.TOTAL_SALES, COLUMN_GENERAL) is None


def test_主表列取值缺口返回None而非零():
    """MainFormColumn.get 对缺口行次返回 None——调用方必须显式处理，不能当 0 用。"""
    gap = gap_for(MainFormRow.ADDITIONAL_DEDUCTION, COLUMN_GENERAL)
    column = MainFormColumn(
        values={MainFormRow.OUTPUT_TAX: Decimal("1000.00")},
        gaps=(gap,),
    )
    assert column.get(MainFormRow.OUTPUT_TAX) == Decimal("1000.00")
    assert column.get(MainFormRow.ADDITIONAL_DEDUCTION) is None
    assert column.get(MainFormRow.ADDITIONAL_DEDUCTION) != Decimal("0"), (
        "缺口不得退化成 0：0 会被读成「申报了 0 元」"
    )


def test_缺口与数值不重叠():
    """同一行次不能既在 values 又在 gaps 里，否则读侧无法判断该信哪个。"""
    gap = gap_for(MainFormRow.ADDITIONAL_DEDUCTION, COLUMN_GENERAL)
    column = MainFormColumn(
        values={MainFormRow.OUTPUT_TAX: Decimal("100.00")},
        gaps=(gap,),
    )
    overlap = set(column.values) & {g.row for g in column.gaps}
    assert not overlap, f"缺口与数值重叠：{overlap}"
