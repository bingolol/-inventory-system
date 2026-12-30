"""T8/T7共用原单身份事实，不碰任何金额或真实账本。"""
from datetime import date

from domain.settlement_source import (
    CONFIRMED, CONFLICT, UNKNOWN, JournalSource, assess_reversal_origin,
    assess_settlement_source, owned_document, strict_document_ref,
)


def test_same_owner_and_exact_original_source_are_required():
    day = date(2026, 1, 5)
    payment = owned_document("payment", 2, 10, day)
    purchase = owned_document("purchase_order", 3, 10, day)
    target = strict_document_ref("purchase_order", 3)
    result = assess_settlement_source(10, payment, target, purchase)
    assert result.status == CONFIRMED
    assert result.observed_target.ref == target
    assert result.source.business_date == day
    wrong_owner = assess_settlement_source(10, payment, target, owned_document("purchase_order", 3, 99, day))
    wrong_kind = assess_settlement_source(10, payment, target, owned_document("fixed_asset", 3, 10))
    missing_source_date = assess_settlement_source(10, owned_document("payment", 2, 10), target, purchase)
    missing_target = assess_settlement_source(10, payment, target, None)
    assert wrong_owner.status == CONFLICT
    assert wrong_kind.status == CONFLICT
    assert missing_source_date.status == UNKNOWN
    assert missing_target.status == UNKNOWN


def test_unknown_unallocated_and_asset_dates_are_not_guessed():
    day = date(2026, 1, 5)
    receipt = owned_document("receipt", 4, 10, day)
    asset = owned_document("fixed_asset", 5, 10)
    payment = owned_document("payment", 2, 10, day)
    assert strict_document_ref("fixed_asset", "5") is None
    assert strict_document_ref("fixed_asset", True) is None
    assert strict_document_ref("fixed_asset", 0) is None
    assert strict_document_ref("fixed_asset", 5).normalized_id == 5
    assert assess_settlement_source(10, receipt, None, None).status == UNKNOWN
    assert assess_settlement_source(10, receipt, None, None, allow_unallocated=True).status == CONFIRMED
    fact = assess_settlement_source(10, payment, strict_document_ref("fixed_asset", 5), asset)
    assert fact.status == CONFIRMED
    assert fact.observed_target.business_date is None
    assert fact.source.business_date == day


def test_reversal_resolves_original_source_not_reversal_source_id():
    start = date(2026, 1, 5)
    end = date(2026, 2, 3)
    original_ref = strict_document_ref("payment", 7)
    original = JournalSource(20, 31, original_ref, start, False, "posted")
    reversal = JournalSource(20, 41, strict_document_ref("reverse_entry", 999), end, True, "posted", 31)
    fact = assess_reversal_origin(20, reversal, original)
    assert fact.status == CONFIRMED
    assert fact.original_source == original_ref
    assert fact.original_date == start
    assert assess_reversal_origin(20, reversal, None).status == UNKNOWN
    assert assess_reversal_origin(20, reversal, JournalSource(99, 31, original_ref, start, False, "posted")).status == CONFLICT
    assert assess_reversal_origin(20, reversal, JournalSource(20, 32, original_ref, start, False, "posted")).status == CONFLICT
    assert assess_reversal_origin(20, reversal, JournalSource(20, 31, original_ref, start, True, "posted")).status == CONFLICT
