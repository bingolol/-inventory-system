"""P0-2 接线：policy.calculate_income_tax 消费期间资格 assessment。

判据（契约拍板口径：数值与状态分离——assessment.status 是过账判定唯一权威）：
- QUALIFIED → 优惠公式（5%），reduction_item 如常；利润超限仍排除优惠；
- DISQUALIFIED → 25%，reduction_item 带 reject_reason（人核结论程序不推翻）；
- PENDING_REVIEW 且 profit ≤ threshold → small_micro_unconfirmed=True，
  small_micro_missing 用 assessment.missing_fields（缺项为空时用冲突说明），
  tax_payable 仍按 25% 返回参考值（展示允许，T1 闸门负责拦过账）；
  即使 assessment 数值齐全也不拿数值自推优惠；
- PENDING_REVIEW 且 profit > threshold → 25% 正常（利润超限本身排除优惠），
  不置待核；
- qualification=None 保留旧行为（画像字段判定），钉住未接线调用兼容；
- apply_small_micro=False（显式口径诊断端点）不消费 assessment 做判定；
- 结果携带结构化资格信息（qualification_status/missing_fields/conflict_notes），
  消费方不再解析回显文本。
"""
from datetime import date
from decimal import Decimal

from policy.entity_profile import EntityProfile
from policy.policy_engine import calculate_income_tax
from policy.qualification import (
    QUALIFICATION_STATUS_DISQUALIFIED,
    QUALIFICATION_STATUS_PENDING_REVIEW,
    QUALIFICATION_STATUS_QUALIFIED,
    QualificationAssessment,
)

REF_DATE = date(2026, 6, 30)
THRESHOLD = Decimal("3000000")


def _general_profile() -> EntityProfile:
    return EntityProfile(
        vat_type="general", income_type="general",
        surcharge_halved_l3=False, effective_date=REF_DATE,
    )


def _small_scale_profile() -> EntityProfile:
    return EntityProfile(
        vat_type="small_scale", income_type="small_micro",
        surcharge_halved_l3=True, effective_date=REF_DATE,
    )


def _assessment(status, *, employee_count=1, total_assets=Decimal("1000000"),
                industry_restricted=False, reject_reason="",
                missing_fields=(), conflict_notes=()):
    return QualificationAssessment(
        status=status, ref_date=REF_DATE, caliber="prepayment",
        employee_count=employee_count, total_assets=total_assets,
        industry_restricted=industry_restricted, small_micro_declared=True,
        reject_reason=reject_reason, missing_fields=list(missing_fields),
        conflict_notes=list(conflict_notes), sources=[],
    )


class TestQualifiedAssessment:
    def test_qualified_uses_small_micro_formula(self):
        """QUALIFIED → 5% 优惠公式（100000 × 25% × 20% = 5000）。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            qualification=_assessment(QUALIFICATION_STATUS_QUALIFIED))
        assert result.tax_payable == Decimal("5000.00")
        assert result.applied_income_type == "small_micro"
        assert "小型微利企业减免" in result.reduction_item
        assert result.small_micro_unconfirmed is False
        assert result.qualification_status == "qualified"

    def test_qualified_over_threshold_profit_excludes_preference(self):
        """QUALIFIED 只覆盖人数/资产/行业三项；利润超限仍排除优惠 → 25%。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("3500000"),
            qualification=_assessment(QUALIFICATION_STATUS_QUALIFIED))
        assert result.tax_payable == Decimal("875000.00")
        assert "不符合小型微利企业优惠条件" in result.reduction_item


class TestDisqualifiedAssessment:
    def test_disqualified_uses_25pct_with_reject_reason(self):
        """DISQUALIFIED → 25%，原因带 assessment 的核实结论。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            qualification=_assessment(
                QUALIFICATION_STATUS_DISQUALIFIED,
                reject_reason="人工核实：从事限制行业"))
        assert result.tax_payable == Decimal("25000.00")
        assert result.applied_income_type == "general"
        assert result.reduction_item == \
            "不符合小型微利企业优惠条件（人工核实：从事限制行业）"
        assert result.small_micro_unconfirmed is False
        assert result.qualification_status == "disqualified"

    def test_disqualified_small_scale_candidate_lands_general(self):
        """小规模候选（income_type=small_micro）被核实不符合 → 归 general。"""
        result = calculate_income_tax(
            profile=_small_scale_profile(), profit=Decimal("100000"),
            qualification=_assessment(
                QUALIFICATION_STATUS_DISQUALIFIED, reject_reason="用户确认不符合"))
        assert result.tax_payable == Decimal("25000.00")
        assert result.applied_income_type == "general"


class TestPendingReviewAssessment:
    def test_pending_with_full_values_stays_unconfirmed(self):
        """拍板口径：PENDING_REVIEW 即使数值齐全也按待核，不拿 assessment 数值自推 5%。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            qualification=_assessment(QUALIFICATION_STATUS_PENDING_REVIEW))
        assert result.tax_payable == Decimal("25000.00")   # 25% 参考值
        assert result.small_micro_unconfirmed is True
        assert result.applied_income_type == "general"     # 保持候选，不精炼
        assert result.qualification_status == "pending_review"

    def test_pending_missing_fields_carry_into_result(self):
        """待核缺失字段进 small_micro_missing 与结构化字段（含 resolver 补的行业项）。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            qualification=_assessment(
                QUALIFICATION_STATUS_PENDING_REVIEW,
                missing_fields=["从业人数", "资产总额", "行业限制判定"]))
        assert result.small_micro_missing == "从业人数、资产总额、行业限制判定"
        assert result.qualification_missing_fields == \
            ["从业人数", "资产总额", "行业限制判定"]

    def test_pending_conflict_only_falls_back_to_conflict_notes(self):
        """资格与数值矛盾（resolver 降级待核）：missing_fields 为空，用冲突说明。"""
        note = "资格判定与数值矛盾：verify_status=qualified 但从业人数 500 人超过法定上限 300 人。"
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            qualification=_assessment(
                QUALIFICATION_STATUS_PENDING_REVIEW, conflict_notes=[note]))
        assert result.small_micro_missing == note
        assert result.qualification_conflict_notes == [note]

    def test_pending_over_threshold_profit_is_plain_25pct(self):
        """PENDING + 利润超限：利润本身排除优惠，与资格资料无关 → 不置待核。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("3500000"),
            qualification=_assessment(QUALIFICATION_STATUS_PENDING_REVIEW))
        assert result.tax_payable == Decimal("875000.00")
        assert result.small_micro_unconfirmed is False
        assert "年应纳税所得额超过" in result.reduction_item


class TestLossKeepsQualificationState:
    """亏损提前返回必须携带完整的资格状态（与盈利分支同一份已算出结果）。

    亏损月份目标税额为 0，调用方要据此冲回以前计提；若亏损分支把
    small_micro_unconfirmed 回落成 False、qualification_status 回落成空串，
    资格闸门 postable 会变成 True，未核实的冲回就会被放行。
    """

    def test_loss_pending_review_keeps_unconfirmed_and_status(self):
        """PENDING + 亏损：待核标记、缺失项、结构化状态全部保留。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("-423.17"),
            qualification=_assessment(
                QUALIFICATION_STATUS_PENDING_REVIEW,
                missing_fields=["从业人数", "资产总额", "行业限制判定"]))
        assert result.tax_payable == Decimal("0")
        assert result.tax_rate == Decimal("0")
        assert result.small_micro_unconfirmed is True
        assert result.small_micro_missing == "从业人数、资产总额、行业限制判定"
        assert result.qualification_status == "pending_review"
        assert result.qualification_missing_fields == [
            "从业人数", "资产总额", "行业限制判定"]
        assert result.qualification_conflict_notes == []

    def test_loss_pending_conflict_notes_survive(self):
        """PENDING 的冲突说明（无缺失项时）同样不能在亏损分支丢失。"""
        note = "资格判定与数值矛盾：verify_status=qualified 但从业人数 500 人超过法定上限 300 人。"
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("-100"),
            qualification=_assessment(
                QUALIFICATION_STATUS_PENDING_REVIEW, conflict_notes=[note]))
        assert result.small_micro_unconfirmed is True
        assert result.small_micro_missing == note
        assert result.qualification_conflict_notes == [note]

    def test_loss_qualified_keeps_qualified_status(self):
        """QUALIFIED + 亏损：不置待核，但状态字段照常回显 qualified。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("-423.17"),
            qualification=_assessment(QUALIFICATION_STATUS_QUALIFIED))
        assert result.tax_payable == Decimal("0")
        assert result.small_micro_unconfirmed is False
        assert result.qualification_status == "qualified"
        assert result.qualification_missing_fields == []

    def test_loss_disqualified_keeps_disqualified_status(self):
        """DISQUALIFIED + 亏损：状态原样回显，不因亏损变成「未接线」。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("-423.17"),
            qualification=_assessment(
                QUALIFICATION_STATUS_DISQUALIFIED, reject_reason="人工核实：限制行业"))
        assert result.tax_payable == Decimal("0")
        assert result.qualification_status == "disqualified"

    def test_loss_without_assessment_stays_unwired(self):
        """qualification=None（未接线调用）：亏损仍不猜状态，三字段保持空形态。"""
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("-423.17"))
        assert result.tax_payable == Decimal("0")
        assert result.qualification_status == ""
        assert result.qualification_missing_fields is None
        assert result.qualification_conflict_notes is None


class TestLegacyBehaviorPinned:
    def test_none_qualification_keeps_profile_based_decision(self):
        """qualification=None 保留旧行为：画像 employee_count/total_assets 判待核。"""
        profile = EntityProfile(
            vat_type="general", income_type="general",
            surcharge_halved_l3=False, effective_date=REF_DATE,
            employee_count=None, total_assets=None)
        result = calculate_income_tax(profile=profile, profit=Decimal("100000"))
        assert result.tax_payable == Decimal("25000.00")
        assert result.small_micro_unconfirmed is True
        assert result.small_micro_missing == "从业人数、资产总额"
        assert result.qualification_status == ""

    def test_none_qualification_with_profile_values_gets_preference(self):
        """qualification=None + 画像值齐备：5% 优惠（未接线调用兼容）。"""
        profile = EntityProfile(
            vat_type="general", income_type="general",
            surcharge_halved_l3=False, effective_date=REF_DATE,
            employee_count=10, total_assets=Decimal("1000000"))
        result = calculate_income_tax(profile=profile, profit=Decimal("100000"))
        assert result.tax_payable == Decimal("5000.00")

    def test_explicit_caliber_does_not_consume_assessment_for_decision(self):
        """apply_small_micro=False（显式口径诊断端点）不消费 assessment 做判定；
        结构化字段按传入 assessment 原样回显。

        回显要三个字段都验（status / missing_fields / conflict_notes），
        只验 status 时另两个字段丢值也照样绿。
        """
        assessment = _assessment(QUALIFICATION_STATUS_QUALIFIED)
        result = calculate_income_tax(
            profile=_general_profile(), profit=Decimal("100000"),
            apply_small_micro=False,
            qualification=assessment)
        assert result.tax_payable == Decimal("25000.00")
        assert result.applied_income_type == "general"
        assert result.qualification_status == "qualified"
        # 结构化回显：另外两个字段也必须跟着传入的 assessment 走
        assert result.qualification_missing_fields == assessment.missing_fields
        assert result.qualification_conflict_notes == assessment.conflict_notes
