"""A comparison's missing evidence and proved discrepancy cannot share a default."""
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from services.reconciliation_format import (
    ITEM_DIFFERENCE, ITEM_PENDING, _difference_item, _independent_item, _make_item,
)


def _facts():
    return dict(section="orders", category="sample", category_label="合成核对",
                root_cause="sample", root_cause_label="合成依据", ledger={},
                earliest_date=None, source_document={}, related_transactions=[],
                related_vouchers=[], basis="合成来源", handling_entry={},
                expected_value="10.00", actual_value=None, difference_amount=None,
                direction=None, missing_actual=True)


@pytest.mark.parametrize("constructor", (_independent_item, _make_item))
def test_missing_or_unknown_evidence_status_cannot_be_invented(constructor):
    facts = _facts()
    if constructor is _make_item:
        facts["evidence_identity"] = "independent"
    with pytest.raises(TypeError, match="status"):
        constructor(**facts)
    for status in (None, "", "matched", "unknown"):
        with pytest.raises(BusinessError) as exc:
            constructor(status=status, **facts)
        assert exc.value.code == ErrorCode.DATA_INTEGRITY_ERROR
    pending = constructor(status=ITEM_PENDING, **facts)
    assert pending["status"] == ITEM_PENDING
    assert pending["is_difference"] is False
    assert pending["actual_value"] is None and pending["difference_amount"] is None


def test_known_money_difference_and_proven_missing_posting_are_not_pending_or_fabricated_zero():
    facts = _facts()
    for key in ("expected_value", "actual_value", "difference_amount", "direction", "missing_actual"):
        facts.pop(key)
    def compare(expected, actual):
        return _difference_item(
            kind="money", expected=Decimal(expected), actual=Decimal(actual) if actual is not None else None,
            higher_is_overstated=True, **facts)
    assert compare("10", "10") is None
    assert compare("0", None) is None
    unequal = compare("10", "9")
    assert unequal["status"] == ITEM_DIFFERENCE and unequal["is_difference"]
    assert unequal["difference_amount"] == "1.00"
    missing = compare("10", None)
    assert missing["status"] == ITEM_DIFFERENCE and missing["is_difference"]
    assert missing["missing_actual"] and missing["actual_value"] is None
    assert missing["difference_amount"] is None
