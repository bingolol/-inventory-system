"""Report comparison scopes and source verification use explicit canonical facts."""
from decimal import Decimal

import pytest
from pydantic import ValidationError

from enums import ReportDifferenceScope, ReportSourceKind, ReportVerification
from errors import BusinessError
from schemas.report_contract import SourceLinkInput
from services.report_contract import classify_difference
from services.report_precheck import _check_payload


@pytest.mark.parametrize("verification", [
    ReportVerification.CONFIRMED, ReportVerification.USER_STATED,
    ReportVerification.SYSTEM_QUERY, ReportVerification.UNVERIFIED,
])
def test_source_verification_accepts_only_canonical_values(verification):
    link = SourceLinkInput(source_type=ReportSourceKind.REPORT_VERSION, source_id=42,
                           verification=verification)
    assert link.verification == verification
    assert link.source_id == 42
    with pytest.raises(ValidationError):
        SourceLinkInput(source_type=ReportSourceKind.REPORT_VERSION, source_id=42,
                        verification="assumed")


def test_difference_scope_must_be_explicit_and_is_not_a_source_mode():
    args = dict(check_code="test", statement="balance_sheet", line_no=1, name="现金",
                column="end_amount", column_label="期末", level="passed", message="核对")
    with pytest.raises(TypeError, match="scope"):
        _check_payload(**args)
    assert _check_payload(**args, scope=ReportDifferenceScope.LEDGER)["scope"] == "ledger"
    assert classify_difference(Decimal("0.01"), scope=ReportDifferenceScope.LEDGER,
                               rounding_source="换算")["level"] == "must_fix"
    assert classify_difference(Decimal("0.01"), scope=ReportDifferenceScope.EXTERNAL,
                               rounding_source="换算")["level"] == "pending"
    with pytest.raises(BusinessError):
        classify_difference(Decimal("0"), scope="guessed")
