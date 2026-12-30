"""SS-D08：小规模季度附加税必须应用教育费附加/地方教育附加免征。

验收口径：季度销售 200,000、增值税 1,000，正确应为城建 70 / 教育 0 / 地方 0；
修复前固定按 7%/3%/2% 算，多计 50。免征判断复用 policy.is_edu_surcharge_exempt，
不在计算路径复制阈值。
"""
from datetime import date
from decimal import Decimal

from accounting_guide.tax_modules import build_module_surcharge

REF_DATE = date(2026, 6, 30)


def _amounts(result):
    return {item["name"]: Decimal(str(item["amount"])) for item in result["breakdown"]}


def test_quarterly_sales_under_threshold_exempts_edu_and_local():
    result = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE,
        quarterly_sales=200_000, apply_edu_exemption=True)

    amounts = _amounts(result)
    assert amounts["城市建设维护税"] == Decimal("70.00")
    assert amounts["教育费附加"] == Decimal("0.00")
    assert amounts["地方教育附加"] == Decimal("0.00")
    assert result["total"] == 70.0
    assert result["edu_surcharge_exempt"] is True
    assert "免征" in result["reduction_note"]


def test_threshold_is_inclusive_at_300000():
    """财税〔2016〕12 号「不超过 30 万」含本数：30 万整仍免征，30 万零 1 分起征。"""
    at_threshold = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE,
        quarterly_sales=300_000, apply_edu_exemption=True)
    above = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE,
        quarterly_sales=300_000.01, apply_edu_exemption=True)

    assert at_threshold["edu_surcharge_exempt"] is True
    assert at_threshold["total"] == 70.0
    assert above["edu_surcharge_exempt"] is False
    assert _amounts(above)["教育费附加"] == Decimal("30.00")
    assert _amounts(above)["地方教育附加"] == Decimal("20.00")
    assert above["total"] == 120.0


def test_general_taxpayer_keeps_edu_charge_in_quarterly_module():
    """一般纳税人按月申报，本模块没有月销售额，不能套季度免征口径。"""
    result = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE,
        quarterly_sales=200_000, apply_edu_exemption=False)

    assert result["edu_surcharge_exempt"] is False
    assert result["total"] == 120.0


def test_monthly_education_surcharge_boundary_differs_from_vat():
    monthly_equal = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE, quarterly_sales=100000,
        apply_edu_exemption=True, filing_cycle="monthly")
    monthly_above = build_module_surcharge(
        1000.0, False, "city", ref_date=REF_DATE, quarterly_sales=100000.01,
        apply_edu_exemption=True, filing_cycle="monthly")
    zero_tax = build_module_surcharge(
        0.0, False, "city", ref_date=REF_DATE, quarterly_sales=90000,
        apply_edu_exemption=True, filing_cycle="monthly")
    assert monthly_equal["edu_surcharge_exempt"] is True
    assert _amounts(monthly_equal) == {
        "城市建设维护税": Decimal("70"), "教育费附加": Decimal("0"), "地方教育附加": Decimal("0")}
    assert monthly_above["edu_surcharge_exempt"] is False
    assert _amounts(monthly_above) == {
        "城市建设维护税": Decimal("70"), "教育费附加": Decimal("30"), "地方教育附加": Decimal("20")}
    assert zero_tax["total"] == 0
    assert _amounts(zero_tax) == {
        "城市建设维护税": Decimal("0"), "教育费附加": Decimal("0"), "地方教育附加": Decimal("0")}
