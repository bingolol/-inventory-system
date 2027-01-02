"""Existing protected vouchers are evidence, not authorization for a different source.

These are actual integration-adapter calls against isolated synthetic books,
real JournalEngine and SQLite, not mocked returns. Public command admission and
force/reopen semantics have separate real HTTP regression coverage.
"""
from datetime import date
from decimal import Decimal as D

import pytest

from account_codes import BANK_DEPOSITS, PROFIT_FOR_YEAR, VAT_UNPAID, VAT_UNPAID_TRANSFER
from errors import BusinessError, ErrorCode
from finance_integration import post_journal, reverse_journal
from tests.integration.test_engine_journal_tax_period_sources import (
    CLOSE_KEY, DAY, VAT_KEY, _close_payload, _lines, _physical, _vat, _vat_payload,
    books,  # noqa: F401 - register the existing two-book pytest fixture
)

pytestmark = pytest.mark.integration


def _reject(db, account_id, move_type, source):
    before = _physical(db)
    with pytest.raises(BusinessError) as error:
        post_journal(db, account_id, move_type, source)
    assert error.value.code == ErrorCode.DATA_INTEGRITY_ERROR
    assert _physical(db) == before
    assert not db.new and not db.dirty and not db.deleted


def _replay(db, account_id, move_type, source, original):
    before = _physical(db)
    result = post_journal(db, account_id, move_type, source)
    assert result.id == original.id and result.ledger_id == original.ledger_id
    assert result.state == "posted" and result.tax_declaration_id == original.tax_declaration_id
    assert result.account_period_id == original.account_period_id and result.date_l1 == original.date_l1
    assert _physical(db) == before
    assert not db.new and not db.dirty and not db.deleted


def test_existing_tax_voucher_cannot_supply_missing_foreign_or_wrong_source(db, books):
    aa, ba, la, lb, pa, _ = books
    va = _vat(db, aa, "60")
    vb = _vat(db, ba, "90")
    db.commit()
    source = _vat_payload(va, "60")
    other_source = _vat_payload(vb, "90")
    original = post_journal(db, aa, "vat_transfer_out", source)
    other = post_journal(db, ba, "vat_transfer_out", other_source)
    assert original.ledger_id == la and other.ledger_id == lb
    assert _lines(db, original) == [(VAT_UNPAID_TRANSFER, D(60), D(0)), (VAT_UNPAID, D(0), D(60))]
    _replay(db, aa, "vat_transfer_out", source, original)
    _replay(db, ba, "vat_transfer_out", other_source, other)
    for bad in (
        {**source, "tax_declaration_id": None},
        {**source, "tax_declaration_id": vb.id},
        {**source, "tax_declaration_id": 999999},
        {**source, "date": None},
        {**source, "date": date(2026, 6, 29)},
        {**source, "date": "2026-06-30-wrong"},
        {**source, "account_period_id": pa},
        {**source, "is_reversal": True, "original_move_id": other.id},
    ):
        _reject(db, aa, "vat_transfer_out", bad)
    _reject(db, aa, "period_close", source)
    _reject(db, aa, "reverse_entry", source)
    _reject(db, ba, "vat_transfer_out", source)


def test_exact_tax_version_replay_is_not_first_same_period_hash(db, books):
    aa, _, _, _, _, _ = books
    va = _vat(db, aa, "60")
    db.commit()
    source = _vat_payload(va, "60")
    old = post_journal(db, aa, "vat_transfer_out", source)
    revision = _vat(db, aa, "65", previous=va)
    db.commit()
    current_source = _vat_payload(revision, "65")
    # A new version has no original receipt yet; the old period hash does not
    # prove that this version was posted.
    _reject(db, aa, "vat_transfer_out", current_source)
    reverse = reverse_journal(db, aa, "vat_transfer_out", VAT_KEY, force=True,
                              tax_declaration_id=revision.id, exact_original_move_id=old.id)
    assert reverse.reversed_entry_id == old.id and reverse.tax_declaration_id == revision.id
    rebuilt = post_journal(db, aa, "vat_transfer_out", current_source, force=True)
    assert rebuilt.id != old.id and rebuilt.amount_total_l2 == D(65)
    assert _lines(db, rebuilt) == [(VAT_UNPAID_TRANSFER, D(65), D(0)), (VAT_UNPAID, D(0), D(65))]
    _replay(db, aa, "vat_transfer_out", current_source, rebuilt)
    # Readback of the exact historical tax version is not a second posting.
    _replay(db, aa, "vat_transfer_out", source, old)


def test_existing_period_voucher_requires_its_explicit_period_and_actual_date(db, books):
    aa, ba, la, lb, pa, pb = books
    source = _close_payload(pa)
    other_source = _close_payload(pb)
    origin = post_journal(db, aa, "period_close", source)
    other = post_journal(db, ba, "period_close", other_source)
    assert origin.ledger_id == la and other.ledger_id == lb and origin.amount_total_l2 == D(12)
    _replay(db, aa, "period_close", source, origin)
    _replay(db, ba, "period_close", other_source, other)
    for bad in (
        {**source, "account_period_id": None},
        {**source, "account_period_id": pb},
        {**source, "date": None},
        {**source, "date": date(2026, 6, 29)},
        {**source, "date": "2026-06-30-invalid"},
        {**source, "tax_declaration_id": 1},
        {**source, "reversed_entry_id": other.id},
    ):
        _reject(db, aa, "period_close", bad)
    _reject(db, aa, "vat_transfer_out", source)
    # A genuinely ordinary voucher is still idempotent, but it must not be
    # returned as proof of a protected posting with a different layout type.
    ordinary = {"date": DAY, "source_model": "opening_balance", "source_id": 654,
                "lines": [{"account_code": BANK_DEPOSITS, "debit": D(90), "credit": D(0)},
                          {"account_code": PROFIT_FOR_YEAR, "debit": D(0), "credit": D(90)}]}
    opening = post_journal(db, aa, "opening_balance", ordinary)
    _replay(db, aa, "opening_balance", ordinary, opening)
    _reject(db, aa, "period_close", ordinary)
    reversed_move = reverse_journal(db, aa, "period_close", CLOSE_KEY, reversal_date=DAY,
                                   force=True, account_period_id=pa, exact_original_move_id=origin.id)
    assert reversed_move.reversed_entry_id == origin.id
    rebuilt = post_journal(db, aa, "period_close", source, force=True)
    assert rebuilt.id != origin.id and rebuilt.account_period_id == pa
    # Period source alone cannot distinguish two distinct original attempts.
    _reject(db, aa, "period_close", source)
