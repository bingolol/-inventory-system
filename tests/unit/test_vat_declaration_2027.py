"""2027 版申报表数据映射与缺口（#390）

钉住的核心纪律：**本系统没有输入源的栏次必须是缺口，不能是 0。**

0 是金额值不是空值（`docs/架构/单一真相源原则.md` §2.9、护栏 G-40/G-54）。
把「无即征即退业务」写成 0，会让用户以为「本属期即征即退项目申报了 0 元」。

运行：pytest tests/unit/test_vat_declaration_2027.py -v
"""
from datetime import date
from decimal import Decimal

import pytest

from policy.policy_engine import VATResult
from policy.vat_declaration_2027 import DeclarationFacts, build_main_form
from policy.vat_form_2027 import (
    COLUMN_GENERAL,
    COLUMN_IMMEDIATE_REFUND,
    MainFormRow,
)


def _result(**overrides) -> VATResult:
    """构造一个一般纳税人口径的 VATResult。"""
    base = dict(
        total_revenue_l1=Decimal("100000.00"),
        tax_rate=Decimal("0.13"),
        tax_payable_gross=Decimal("13000.00"),
        tax_reduction=Decimal("0"),
        tax_payable=Decimal("3000.00"),
        reduction_item="一般纳税人",
        reduction_amount=Decimal("0"),
        ordinary_tax=Decimal("0"),
        special_tax_1pct=Decimal("0"),
        special_tax_3pct=Decimal("0"),
    )
    base.update(overrides)
    return VATResult(**base)


def _facts(**overrides) -> DeclarationFacts:
    base = dict(
        total_revenue=Decimal("100000.00"),
        output_tax=Decimal("13000.00"),
        input_tax=Decimal("10000.00"),
        prior_carry_forward=Decimal("0.00"),
    )
    base.update(overrides)
    return DeclarationFacts(**base)


PERIOD_2027 = date(2027, 1, 1)


# ── 主表基本映射 ───────────────────────────────────────────────────

def test_一般项目销项进项按事实填():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    values = form["general"]["values"]
    assert values[MainFormRow.TOTAL_SALES] == 100000.00
    assert values[MainFormRow.OUTPUT_TAX] == 13000.00
    assert values[MainFormRow.INPUT_TAX] == 10000.00


def test_公式行按事实算():
    """0B05=0B02+0B03-0B04；0B06 孰小；0B07=0B01-0B06；0B08=0B05-0B06。"""
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    v = form["general"]["values"]
    # 进项 10000 + 留抵 0 - 转出 0 = 10000；销项 13000 > 10000，实际抵扣 10000
    assert v[MainFormRow.DEDUCTIBLE_TOTAL] == 10000.00
    assert v[MainFormRow.ACTUAL_DEDUCTION] == 10000.00
    assert v[MainFormRow.GENERAL_METHOD_TAX] == 3000.00
    assert v[MainFormRow.ENDING_CARRY_FORWARD] == 0.00
    assert v[MainFormRow.TOTAL_TAX_PAYABLE] == 3000.00
    assert v[MainFormRow.SUPPLEMENT_OR_REFUND] == 3000.00


def test_留抵大于销项时抵扣封顶():
    facts = _facts(input_tax=Decimal("20000.00"))
    form = build_main_form(_result(), facts, period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert v[MainFormRow.ACTUAL_DEDUCTION] == 13000.00, "实际抵扣不超过销项"
    assert v[MainFormRow.GENERAL_METHOD_TAX] == 0.00
    assert v[MainFormRow.ENDING_CARRY_FORWARD] == 7000.00, "未抵完的进项结转下期"


def test_上期留抵参与抵扣():
    facts = _facts(input_tax=Decimal("5000.00"),
                   prior_carry_forward=Decimal("3000.00"))
    form = build_main_form(_result(), facts, period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert v[MainFormRow.DEDUCTIBLE_TOTAL] == 8000.00
    assert v[MainFormRow.GENERAL_METHOD_TAX] == 5000.00


def test_非新表属期拒绝构造():
    """2026 年属期不该走新表映射，防止误用。"""
    with pytest.raises(ValueError, match="只用于 2027 版新表"):
        build_main_form(_result(), _facts(), period_start=date(2026, 10, 1))


# ── 缺口不是 0（本票核心）─────────────────────────────────────────

def test_加计抵减是缺口不是零():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert MainFormRow.ADDITIONAL_DEDUCTION not in v, (
        "0B09 无业务事实，必须缺席 values（缺口），不能填 0"
    )
    gap_rows = {g["row"] for g in form["general"]["gaps"]}
    assert MainFormRow.ADDITIONAL_DEDUCTION in gap_rows
    gap = next(g for g in form["general"]["gaps"]
               if g["row"] == MainFormRow.ADDITIONAL_DEDUCTION)
    assert "加计抵减" in gap["reason"]


def test_简易计税是缺口不是零():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    assert MainFormRow.SIMPLIFIED_METHOD_TAX not in form["general"]["values"]
    gap_rows = {g["row"] for g in form["general"]["gaps"]}
    assert MainFormRow.SIMPLIFIED_METHOD_TAX in gap_rows


def test_线上交易销售额是缺口不是零():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    assert MainFormRow.ONLINE_SALES not in form["general"]["values"]
    gap = next(g for g in form["general"]["gaps"]
               if g["row"] == MainFormRow.ONLINE_SALES)
    assert "渠道" in gap["reason"] or "互联网" in gap["reason"]


def test_进项转出未提供时是缺口():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    assert MainFormRow.INPUT_TAX_TRANSFER_OUT not in form["general"]["values"]
    gap_rows = {g["row"] for g in form["general"]["gaps"]}
    assert MainFormRow.INPUT_TAX_TRANSFER_OUT in gap_rows


def test_进项转出提供时按事实填():
    facts = _facts(input_tax_transfer_out=Decimal("500.00"))
    form = build_main_form(_result(), facts, period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert v[MainFormRow.INPUT_TAX_TRANSFER_OUT] == 500.00
    # 转出参与 0B05 计算：10000 + 0 - 500 = 9500
    assert v[MainFormRow.DEDUCTIBLE_TOTAL] == 9500.00


def test_即征即退整列都是缺口():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    immediate = form["immediate_refund"]
    assert immediate["values"] == {}, (
        "即征即退列无任何事实，values 必须为空"
    )
    assert len(immediate["gaps"]) > 0, "缺口必须显式列出"
    for gap in immediate["gaps"]:
        assert gap["column"] == COLUMN_IMMEDIATE_REFUND
        assert "即征即退" in gap["reason"]


def test_缺口没有重复行次():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    keys = [(g["row"], g["column"]) for g in form["general"]["gaps"]]
    assert len(keys) == len(set(keys)), f"缺口重复：{keys}"


def test_映射结果的缺口与数值不重叠():
    """同一行次不能既报数值又报缺口，否则读侧不知道该信哪个。"""
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    for col_name in ("general", "immediate_refund"):
        col = form[col_name]
        overlap = set(col["values"]) & {g["row"] for g in col["gaps"]}
        assert not overlap, f"{col_name} 缺口与数值重叠：{overlap}"


def test_缺口全部带原因():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    for gap in form["gaps"]:
        assert gap["reason"].strip(), f"缺口 {gap['row']} 没有原因说明"


# ── 减征额与预缴 ──────────────────────────────────────────────────

def test_减征额提供时进0B20():
    facts = _facts(tax_reduction=Decimal("2000.00"))
    form = build_main_form(_result(), facts, period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert v[MainFormRow.TAX_REDUCTION] == 2000.00
    assert v[MainFormRow.TOTAL_TAX_PAYABLE] == 1000.00, "3000 - 2000 = 1000"


def test_减征额未提供时是缺口():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    gap_rows = {g["row"] for g in form["general"]["gaps"]}
    assert MainFormRow.TAX_REDUCTION in gap_rows


def test_预缴抵减算出应补税额():
    facts = _facts(prepaid_offset=Decimal("1000.00"))
    form = build_main_form(_result(), facts, period_start=PERIOD_2027)
    v = form["general"]["values"]
    assert v[MainFormRow.PREPAID_OFFSET] == 1000.00
    assert v[MainFormRow.SUPPLEMENT_OR_REFUND] == 2000.00, "3000 - 1000 = 2000"


def test_无预缴时是缺口且应补等于应纳():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    gap_rows = {g["row"] for g in form["general"]["gaps"]}
    assert MainFormRow.PREPAID_OFFSET in gap_rows
    assert form["general"]["values"][MainFormRow.SUPPLEMENT_OR_REFUND] == 3000.00


# ── 版本标注 ──────────────────────────────────────────────────────

def test_返回体带新表版本():
    form = build_main_form(_result(), _facts(), period_start=PERIOD_2027)
    assert form["form_version"] == "2027"
