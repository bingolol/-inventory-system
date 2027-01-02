"""Business status labels must cover exactly the exported authoritative values."""
from enums import ALL_ENUMS, ENUM_LABELS, IntakeBusinessStatus, ReportExplanationStatus


def test_intake_status_export_covers_all_labels():
    values = ALL_ENUMS["intake_business_status"]
    assert set(values) == {IntakeBusinessStatus.DRAFT, IntakeBusinessStatus.PREVIEWED,
                           IntakeBusinessStatus.EXECUTING, IntakeBusinessStatus.EXECUTED,
                           IntakeBusinessStatus.FAILED}
    assert set(ENUM_LABELS["intake_business_status"]) == set(values)
    assert ENUM_LABELS["intake_business_status"][IntakeBusinessStatus.EXECUTED] == "已执行入账"


def test_report_explanation_status_export_covers_all_labels():
    values = ALL_ENUMS["report_explanation_status"]
    assert set(values) == {ReportExplanationStatus.DRAFT, ReportExplanationStatus.CONFIRMED,
                           ReportExplanationStatus.ARCHIVED}
    assert set(ENUM_LABELS["report_explanation_status"]) == set(values)
    assert ENUM_LABELS["report_explanation_status"][ReportExplanationStatus.ARCHIVED] == "已归档"
