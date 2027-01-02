"""Direct-engine defense in depth, independent of the authorized command gate.

All original documents and both ledgers are explicit synthetic test fixtures.
Business writes here exercise the real JournalEngine/SQLite triggers and no
mock layout. The public HTTP/MCP contract tests separately cover permission
and parent-command admission.
"""
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from account_codes import (
    BANK_DEPOSITS, MAIN_BUSINESS_INCOME, PROFIT_FOR_YEAR,
    TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
    TAX_SURCHARGE_LOCAL_EDUCATION, VAT_UNPAID, VAT_UNPAID_TRANSFER,
)
from engine_journal import JournalEngine
from errors import BusinessError, ErrorCode
from factories import ensure_default_account
from finance_integration import get_existing_ledger_id, reverse_journal
from models_finance import (
    AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount, LedgerAccountBalance,
    SurchargeDeclaration, VATDeclaration, VoucherSequence,
)
from services.tax_declaration_versions import replace_current, request_digest
from utils.period import period_hash

pytestmark = pytest.mark.integration
DAY = date(2026, 6, 30)
PERIOD = "2026-06"
VAT_KEY = period_hash(PERIOD, "vat_xfer")
CLOSE_KEY = period_hash(PERIOD, "period_close")


@pytest.fixture
def books(db):
    a = ensure_default_account(db, 71, "合成来源A", "journal_source_a", taxpayer_type="general")
    b = ensure_default_account(db, 72, "合成来源B", "journal_source_b", taxpayer_type="general")
    la, lb = get_existing_ledger_id(db, a.id), get_existing_ledger_id(db, b.id)
    assert la != lb and la is not None and lb is not None
    pa = AccountPeriod(ledger_id=la, name=PERIOD, date_start=date(2026, 6, 1), date_end=DAY, state="open")
    pb = AccountPeriod(ledger_id=lb, name=PERIOD, date_start=date(2026, 6, 1), date_end=DAY, state="open")
    db.add_all([pa, pb])
    db.flush()
    db.commit()
    return a.id, b.id, la, lb, pa.id, pb.id


def _vat(db, aid, amount, *, previous=None):
    row = VATDeclaration(
        account_id=aid, period=PERIOD, taxpayer_type="general",
        total_revenue_l1=D("1000"), output_tax_l1=D(amount), input_tax_l1=D(0),
        carry_forward_l1=D(0), vat_payable_l1=D(amount), declared_vat_l1=D(amount),
        period_start=date(2026, 6, 1), period_end=DAY, declared_at=datetime(2026, 7, 15),
        source_evidence="合成已核实税申报原件", verification_status="verified", is_current=True,
    )
    if previous is None:
        db.add(row)
        db.flush()
    else:
        replace_current(db, previous, row, "合成真实更正原因",
                        request_digest({"period": PERIOD, "amount": D(amount), "previous": previous.id}))
    return row


def _vat_payload(row, amount):
    return {"date": DAY, "source_model": "vat_transfer_out", "source_id": VAT_KEY,
            "tax_declaration_id": row.id, "amount": D(amount)}


def _reverse_payload(move, **sources):
    return {"date": DAY, "source_model": move.source_type, "source_id": move.source_id,
            "original_move_id": move.id, "reversed_entry_id": move.id, "is_reversal": True,
            **sources}


def _physical(db):
    # Actual persisted effects, before/after the rejected call (not merely
    # after a test rollback).
    tables = (AccountMove, AccountMoveLine, LedgerAccountBalance, VoucherSequence)
    return tuple(tuple(db.execute(model.__table__.select().order_by(model.id)).all()) for model in tables)


def _reject(db, ledger_id, kind, payload):
    baseline = _physical(db)
    with pytest.raises(BusinessError) as exc:
        JournalEngine(db).post(ledger_id, kind, payload)
    assert exc.value.code == ErrorCode.DATA_INTEGRITY_ERROR
    assert _physical(db) == baseline
    assert not db.new and not db.dirty and not db.deleted


def _lines(db, move):
    return [(code, line.debit_l2, line.credit_l2)
            for line, code in db.query(AccountMoveLine, LedgerAccount.code).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
            ).filter(AccountMoveLine.move_id == move.id).order_by(AccountMoveLine.id)]


def test_actual_tax_facts_require_exact_amount_components_and_ledger(db, books):
    aa, ba, la, lb, _, _ = books
    va = _vat(db, aa, "60")
    vb = _vat(db, ba, "90")
    surcharge = SurchargeDeclaration(
        account_id=aa, period=PERIOD, vat_declaration_id=va.id, vat_payable_l1=D("60"),
        urban_construction_tax_l1=D("7"), education_surcharge_l1=D("3"), local_education_surcharge_l1=D("2"),
        total_l1=D("12"), declared_at=datetime(2026, 7, 15), verification_status="verified",
        source_evidence="合成三项真实回执",
    )
    db.add(surcharge)
    db.commit()

    source = _vat_payload(va, "60")
    _reject(db, la, "vat_transfer_out", {**source, "amount": D("61")})
    _reject(db, la, "vat_transfer_out", {**source, "tax_declaration_id": None})
    _reject(db, la, "vat_transfer_out", _vat_payload(vb, "90"))
    _reject(db, la, "vat_transfer_out", {**source, "source_id": VAT_KEY + 1})
    _reject(db, la, "tax_income", source)
    _reject(db, la, "vat_transfer_out", {**source, "is_reversal": True})
    posted = JournalEngine(db).post(la, "vat_transfer_out", source)
    assert posted.state == "posted" and posted.tax_declaration_id == va.id
    assert _lines(db, posted) == [(VAT_UNPAID_TRANSFER, D(60), D(0)), (VAT_UNPAID, D(0), D(60))]
    _reject(db, la, "vat_transfer_out", source)

    taxes = {TAX_SURCHARGE_CITY_CONSTRUCTION: D(7), TAX_SURCHARGE_EDUCATION: D(3), TAX_SURCHARGE_LOCAL_EDUCATION: D(2)}
    surcharge_source = {"date": DAY, "source_model": "tax_surcharge", "source_id": period_hash(PERIOD, "surcharge"),
                        "tax_declaration_id": surcharge.id, "taxes": taxes}
    _reject(db, la, "tax_surcharge", {**surcharge_source, "taxes": {**taxes,
                                   TAX_SURCHARGE_CITY_CONSTRUCTION: D(6), TAX_SURCHARGE_EDUCATION: D(4)}})
    posted_surcharge = JournalEngine(db).post(la, "tax_surcharge", surcharge_source)
    assert posted_surcharge.state == "posted" and posted_surcharge.amount_total_l2 == D(12)
    actual = {code: debit for code, debit, credit in _lines(db, posted_surcharge) if debit > 0}
    assert actual == taxes


def test_tax_reversal_root_and_version_must_match_before_any_financial_write(db, books):
    aa, ba, la, lb, _, _ = books
    va, vb = _vat(db, aa, "60"), _vat(db, ba, "90")
    old = JournalEngine(db).post(la, "vat_transfer_out", _vat_payload(va, "60"))
    outside = JournalEngine(db).post(lb, "vat_transfer_out", _vat_payload(vb, "90"))
    # Same current declaration is not authorization to reverse its own original.
    _reject(db, la, "reverse_entry", _reverse_payload(old, tax_declaration_id=va.id))
    revision = _vat(db, aa, "65", previous=va)
    db.commit()
    reverse = _reverse_payload(old, tax_declaration_id=revision.id)
    _reject(db, la, "vat_transfer_out", _vat_payload(revision, "65"))  # old still active
    _reject(db, la, "reverse_entry", {**reverse, "original_move_id": outside.id})
    _reject(db, la, "reverse_entry", _reverse_payload(outside, tax_declaration_id=revision.id))
    _reject(db, la, "reverse_entry", {**reverse, "tax_declaration_id": va.id})
    _reject(db, la, "reverse_entry", {**reverse, "is_reversal": False, "reversed_entry_id": None})
    _reject(db, la, "reverse_entry", {**reverse, "source_model": "manual", "source_id": 9999, "tax_declaration_id": None})
    _reject(db, la, "reverse_entry", {**reverse, "source_id": VAT_KEY + 1})

    result = reverse_journal(db, aa, "vat_transfer_out", VAT_KEY, force=True,
                             tax_declaration_id=revision.id, exact_original_move_id=old.id)
    assert result.reversed_entry_id == old.id and result.tax_declaration_id == revision.id and result.is_reversal
    assert _lines(db, result) == [(VAT_UNPAID_TRANSFER, D(0), D(60)), (VAT_UNPAID, D(60), D(0))]
    _reject(db, la, "reverse_entry", reverse)
    rebuilt = JournalEngine(db).post(la, "vat_transfer_out", _vat_payload(revision, "65"))
    assert rebuilt.amount_total_l2 == D(65) and not rebuilt.is_reversal
    _reject(db, la, "vat_transfer_out", _vat_payload(revision, "65"))
    assert db.get(AccountMove, outside.id).amount_total_l2 == D(90)


def _close_payload(pid):
    return {"date": DAY, "source_model": "period_close", "source_id": CLOSE_KEY, "account_period_id": pid,
            "lines": [{"account_code": MAIN_BUSINESS_INCOME, "debit": D(12), "credit": D(0)},
                      {"account_code": PROFIT_FOR_YEAR, "debit": D(0), "credit": D(12)}]}


def test_period_identity_and_all_reversal_root_fields_are_authoritative(db, books):
    aa, _, la, lb, pa, pb = books
    source = _close_payload(pa)
    _reject(db, la, "period_close", {**source, "account_period_id": None})
    _reject(db, la, "period_close", _close_payload(pb))
    _reject(db, la, "tax_income", {"date": DAY, "source_model": "tax_income", "source_id": 9171, "amount": D(77)})
    _reject(db, la, "tax_income", {**source, "amount": D(77)})
    old = JournalEngine(db).post(la, "period_close", source)
    other = JournalEngine(db).post(lb, "period_close", _close_payload(pb))
    reverse = _reverse_payload(old, account_period_id=pa)
    _reject(db, la, "reverse_entry", {**reverse, "original_move_id": other.id})
    _reject(db, la, "reverse_entry", {**reverse, "is_reversal": False, "reversed_entry_id": None})
    _reject(db, la, "reverse_entry", {**reverse, "account_period_id": None})
    _reject(db, la, "reverse_entry", {**reverse, "account_period_id": pb})
    result = reverse_journal(db, aa, "period_close", CLOSE_KEY, reversal_date=DAY, force=True,
                             account_period_id=pa, exact_original_move_id=old.id)
    assert result.is_reversal and result.reversed_entry_id == old.id and result.account_period_id == pa
    assert _lines(db, result) == [(MAIN_BUSINESS_INCOME, D(0), D(12)), (PROFIT_FOR_YEAR, D(12), D(0))]
    _reject(db, la, "reverse_entry", reverse)
    new = JournalEngine(db).post(la, "period_close", source)
    assert new.id != old.id and new.account_period_id == pa


def test_formal_vat_correction_of_proven_accounting_period_original_remains_legal(db, books):
    aa, _, la, _, pa, _ = books
    original = JournalEngine(db).post(la, "vat_transfer_out", {
        "date": DAY, "source_model": "vat_transfer_out", "source_id": VAT_KEY,
        "account_period_id": pa, "amount": D(60),
    })
    initial = _vat(db, aa, "60")
    correction = _vat(db, aa, "65", previous=initial)
    db.commit()
    _reject(db, la, "reverse_entry", _reverse_payload(original, account_period_id=pa))
    reverse = reverse_journal(db, aa, "vat_transfer_out", VAT_KEY, force=True,
                              tax_declaration_id=correction.id, exact_original_move_id=original.id)
    assert reverse.tax_declaration_id == correction.id and reverse.account_period_id is None
    assert reverse.reversed_entry_id == original.id
    assert _lines(db, reverse) == [(VAT_UNPAID_TRANSFER, D(0), D(60)), (VAT_UNPAID, D(60), D(0))]
    rebuilt = JournalEngine(db).post(la, "vat_transfer_out", _vat_payload(correction, "65"))
    assert rebuilt.tax_declaration_id == correction.id and rebuilt.amount_total_l2 == D(65)


def test_generic_reversal_uses_same_original_and_same_ledger_not_tax_alias(db, books):
    aa, _, la, lb, _, _ = books
    source = {"date": DAY, "source_model": "opening_balance", "source_id": 654,
              "lines": [{"account_code": BANK_DEPOSITS, "debit": D(90), "credit": D(0)},
                        {"account_code": PROFIT_FOR_YEAR, "debit": D(0), "credit": D(90)}]}
    origin = JournalEngine(db).post(la, "opening_balance", source)
    other = JournalEngine(db).post(lb, "opening_balance", source)
    payload = _reverse_payload(origin)
    _reject(db, la, "reverse_entry", {**payload, "original_move_id": other.id})
    _reject(db, la, "reverse_entry", _reverse_payload(other))
    _reject(db, la, "reverse_entry", {**payload, "source_model": "receipt"})
    _reject(db, la, "reverse_entry", {**payload, "source_id": 655})
    _reject(db, la, "reverse_entry", {**payload, "is_reversal": False})
    reverse = reverse_journal(db, aa, "opening_balance", source["source_id"], force=True)
    assert reverse.reversed_entry_id == origin.id and reverse.ledger_id == la and reverse.is_reversal
    assert _lines(db, reverse) == [(BANK_DEPOSITS, D(0), D(90)), (PROFIT_FOR_YEAR, D(90), D(0))]
    _reject(db, la, "reverse_entry", payload)
