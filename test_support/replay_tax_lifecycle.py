"""#378 tax replays on a real authorized synthetic company ledger.

The invoking test supplies a fresh secure application session plus genuine
workspace/ledger authority (not maintenance mode) and a test-owned period
closing callback. No tax return, receipt, payment or voucher is seeded by ORM.
For ordinary declarations, the first idempotent operation is a correction of
an actual earlier declaration: the initial filing has no correction key.
"""
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
import uuid

import pytest

import models
from test_support.replay_dispatch import dispatch
from commands.tax_declaration_commands import DeclareIncomeTax, DeclareSurcharge, DeclareVAT
from commands.tax_payment_registration_commands import ConvertTaxPaymentRegistration, RegisterTaxPayment
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from ledger_authority import require_authorized_ledger
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, IncomeTaxDeclaration,
    LedgerAccount, LedgerAccountBalance, SurchargeDeclaration, TaxPaymentRegistration,
    VATDeclaration,
)
from services.accounting_periods import is_period_closed

D = Decimal
PERIOD = "2026-Q2"
MONTH = "2026-06"
IDENTITY = {"account_id": 1, "operator": "user"}
DECLARED = datetime(2026, 7, 15)
CORRECTED = datetime(2026, 7, 16)
REASON = "合成税务原件订正：复核正式回执后保留原版本"
TRACKED = (
    VATDeclaration, IncomeTaxDeclaration, SurchargeDeclaration, TaxPaymentRegistration,
    models.Payment, models.PersonalAdvance, models.BankTransaction,
    models.BankAccount, AccountMove, AccountMoveLine, AccountPartialReconcile,
    LedgerAccountBalance, models.OperationLog, models.AuditLog,
)


def _scope(db):
    # The dispatch harness must bind the genuine fixture login to the same
    # physical connection. Never turn operator='user' into authorization.
    scope = require_authorized_ledger(db, account_id=1)
    assert scope.gl_ledger_id == get_existing_ledger_id(db, 1)
    assert scope.gl_ledger_id is not None
    return scope


def _snapshot(db):
    db.expire_all()
    # Read actual rows, including values and links, not just aggregate counts.
    return tuple(tuple(tuple(row) for row in db.execute(
        model.__table__.select().order_by(*model.__table__.primary_key.columns)
    )) for model in TRACKED)


def _vat(db, amount="100"):
    # Fresh #378 company uses confirmed small-scale baseline. The ordinary tax
    # command independently checks that this quarter is an actual filing cycle.
    result = dispatch(DeclareVAT(**IDENTITY, period=PERIOD, taxpayer_type="small_scale",
        declared_vat_l1=D(amount), declared_at=DECLARED,
        source_evidence="合成增值税原申报回执 VAT-001"), db)
    row = db.get(VATDeclaration, result["id"])
    assert row.account_id == 1 and row.period == PERIOD and row.is_current
    assert row.taxpayer_type == "small_scale" and row.period_end == date(2026, 6, 30)
    assert row.declared_vat_l1 == D(amount)
    return row


def _income_cmd(period=PERIOD, amount="100", **extra):
    return DeclareIncomeTax(**IDENTITY, period=period,
        actual_tax_payable=D(amount), declared_prepaid_cumulative=D(0),
        tax_supplement=D(amount), reduction_amount=D(0), special_business_prepaid=D(0),
        **{"declared_at": DECLARED, "source_evidence": "合成所得税原申报回执 CIT-001", **extra})


def _income(db, period=PERIOD):
    result = dispatch(_income_cmd(period), db)
    row = db.get(IncomeTaxDeclaration, result["declaration"]["id"])
    assert row.account_id == 1 and row.period == period and row.is_current
    assert row.actual_tax_payable_l1 == row.tax_supplement_l1 == D(100)
    return row


def vat_recipe(db):
    _scope(db)
    old = _vat(db)
    return DeclareVAT(**IDENTITY, period=PERIOD, taxpayer_type="small_scale",
        declared_vat_l1=D(120), declared_at=CORRECTED,
        source_evidence="合成VAT更正回执 VAT-002", force=True,
        expected_current_id=old.id, revision_reason=REASON)


def income_recipe(db):
    _scope(db)
    old = _income(db)
    return _income_cmd(amount="120", force=True, expected_current_id=old.id,
        revision_reason=REASON, declared_at=CORRECTED,
        source_evidence="合成CIT更正回执 CIT-002")


def surcharge_recipe(db):
    _scope(db)
    vat = _vat(db)
    original = dispatch(DeclareSurcharge(**IDENTITY, period=PERIOD,
        vat_declaration_id=vat.id, urban_construction_tax_l1=D(7),
        education_surcharge_l1=D(3), local_education_surcharge_l1=D(2),
        declared_at=DECLARED, source_evidence="合成附加税原申报回执 SUR-001"), db)
    return DeclareSurcharge(**IDENTITY, period=PERIOD, vat_declaration_id=vat.id,
        urban_construction_tax_l1=D(6), education_surcharge_l1=D(4),
        local_education_surcharge_l1=D(2), declared_at=CORRECTED,
        source_evidence="合成附加税更正回执 SUR-002", expected_current_id=original["id"],
        revision_reason=REASON)


def convert_recipe(db):
    _scope(db)
    # Q1 filing and actual later June tax-office/personal payment date. The
    # registration is complete and points to the actual immutable declaration.
    original = dispatch(_income_cmd("2026-Q1", declared_at=datetime(2026, 4, 15),
        source_evidence="合成第一季度所得税原申报回执 CIT-Q1-001"), db)
    declaration_id = original["declaration"]["id"]
    registration = dispatch(RegisterTaxPayment(**IDENTITY, tax_type="income_tax",
        tax_period="2026-Q1", declaration_id=declaration_id, amount_l1=D(100),
        declared_amount_l1=D(100), tax_office_query_date_l1=date(2026, 6, 18),
        personal_payment_date_l1=date(2026, 6, 18), payer_name_l1="合成付款人",
        source_evidence="合成缴款回执 PAY-001", declared_source_evidence="合成第一季度所得税原申报回执 CIT-Q1-001",
        declared_date=date(2026, 4, 15), idempotency_key=f"replay-tax-{uuid.uuid4().hex}"), db)
    assert registration["verification_status"] == "verified"
    assert registration["unverified_fields"] == []
    return ConvertTaxPaymentRegistration(**IDENTITY, registration_id=registration["id"])


TAX_SCENARIOS = {
    "DeclareVAT": vat_recipe,
    "DeclareIncomeTax": income_recipe,
    "DeclareSurcharge": surcharge_recipe,
    "ConvertTaxPaymentRegistration": convert_recipe,
}

TAX_ENTITY_TYPES = {
    "DeclareVAT": "vat_declaration",
    "DeclareIncomeTax": "income_tax_declaration",
    "DeclareSurcharge": "surcharge_declaration",
    "ConvertTaxPaymentRegistration": "tax_payment_registration",
}

_MODELS = {
    "DeclareVAT": VATDeclaration, "DeclareIncomeTax": IncomeTaxDeclaration,
    "DeclareSurcharge": SurchargeDeclaration,
}


def _revision_proof(db, name, cmd, first):
    model = _MODELS[name]
    result = first.get("declaration", first)
    new_id = result["id"]
    old = db.get(model, cmd.expected_current_id)
    new = db.get(model, new_id)
    versions = db.query(model).filter_by(account_id=1, period=PERIOD).all()
    assert {row.id for row in versions} == {old.id, new.id}
    assert new.id != old.id and new.is_current and not old.is_current
    assert new.supersedes_id == old.id and new.source_evidence == cmd.source_evidence
    assert new.revision_reason == REASON and new.declared_at == CORRECTED
    assert old.declared_at == DECLARED and old.source_evidence != new.source_evidence
    if name == "DeclareVAT":
        assert (old.declared_vat_l1, new.declared_vat_l1) == (100, 120)
    elif name == "DeclareIncomeTax":
        assert (old.actual_tax_payable_l1, new.actual_tax_payable_l1) == (100, 120)
        assert new.tax_supplement_l1 == 120
    else:
        assert old.vat_declaration_id == new.vat_declaration_id == cmd.vat_declaration_id
        components = lambda row: (row.urban_construction_tax_l1,
                                  row.education_surcharge_l1, row.local_education_surcharge_l1)
        assert components(old) == (7, 3, 2) and components(new) == (6, 4, 2)
        ledger_id = get_existing_ledger_id(db, 1)
        moves = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="tax_surcharge",
            state="posted").order_by(AccountMove.id).all()
        assert len(moves) == 3
        assert [move.tax_declaration_id for move in moves] == [old.id, new.id, new.id]
        assert moves[1].is_reversal and moves[1].reversed_entry_id == moves[0].id
        assert not moves[2].is_reversal and moves[2].date_l1 == date(2026, 6, 30)
        from account_codes import CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE
        codes = (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE)
        rows = db.query(AccountMoveLine, LedgerAccount.code).join(LedgerAccount).filter(
            AccountMoveLine.move_id.in_([move.id for move in moves]), LedgerAccount.code.in_(codes)).all()
        assert tuple(sum((line.credit_l2-line.debit_l2 for line, code in rows if code==target), D(0))
                     for target in codes) == (6, 4, 2)
    return new_id


def _conversion_proof(db, cmd, first):
    registration = db.get(TaxPaymentRegistration, cmd.registration_id)
    assert registration.status == "converted" and registration.payment_id == first["payment_id"]
    payment = db.get(models.Payment, first["payment_id"])
    assert payment.account_id == 1 and payment.tax_declaration_id == registration.declaration_id
    assert payment.amount_l1 == D(100) and payment.tax_type == "income_tax"
    assert payment.tax_period == "2026-Q1" and payment.payment_date_l1.date() == date(2026, 6, 18)
    assert payment.payment_method == "private_advance"
    advance = db.get(models.PersonalAdvance, first["advance_id"])
    assert advance.account_id == 1 and advance.settled_entity_type == "payment"
    assert advance.settled_entity_id == payment.id and advance.advancer_name == "合成付款人"
    moves = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db,1), source_type="payment",
        source_id=payment.id, state="posted", is_reversal=False).all()
    assert len(moves) == 1 and moves[0].id == first["move_id"]
    assert moves[0].date_l1 == date(2026,6,18)
    return payment.id


def assert_tax_replay(db, command_name, close_period):
    """Exact first success and same key after June closure; no replay business/audit delta.

    close_period is the existing #378 test-owned closure callback. This checks
    closed-state gate ordering, not the month-end business routine itself.
    Small-scale VAT and CIT declarations store evidence only; their new
    correction need not be in an open period. Surcharge actual journal change
    and the conversion's actual payment day are genuine period-locked paths.
    """
    cmd = TAX_SCENARIOS[command_name](db)
    before_moves = db.query(AccountMove).count()
    first = dispatch(cmd, db)
    if command_name == "ConvertTaxPaymentRegistration":
        entity = _conversion_proof(db, cmd, first)
    else:
        entity = _revision_proof(db, command_name, cmd, first)
        if command_name in ("DeclareVAT", "DeclareIncomeTax"):
            assert db.query(AccountMove).count() == before_moves  # evidence only

    # Only the test-owned period row is set closed, never alter a real ledger.
    close_period(db, MONTH)
    assert is_period_closed(db, 1, date(2026,6,18))
    before_replay = _snapshot(db)
    # Retry a fresh command with the same immutable original request.
    replay = dispatch(replace(cmd), db)
    if command_name == "ConvertTaxPaymentRegistration":
        assert replay["idempotent_replay"] is True
        assert tuple(replay[key] for key in ("payment_id","advance_id","move_id")) == tuple(
            first[key] for key in ("payment_id","advance_id","move_id"))
        assert _conversion_proof(db, cmd, replay) == entity
    else:
        assert replay["replayed"] is True and replay["id"] == entity
        assert _revision_proof(db, command_name, cmd, replay) == entity
    assert _snapshot(db) == before_replay

    if command_name != "ConvertTaxPaymentRegistration":
        # Same old original ID but differing evidence is not a replay.
        with pytest.raises(BusinessError) as conflict:
            dispatch(replace(cmd, source_evidence="不同合成更正回执"), db)
        assert conflict.value.code == ErrorCode.VALIDATION_ERROR
        assert _snapshot(db) == before_replay
    if command_name == "DeclareSurcharge":
        # A fresh, genuine money-changing correction of the current version
        # now hits the actual period gate, unlike a same-event receipt read.
        with pytest.raises(BusinessError) as closed:
            dispatch(replace(cmd, expected_current_id=entity, urban_construction_tax_l1=D(8),
                             source_evidence="合成闭期另次更正回执"), db)
        assert closed.value.code == ErrorCode.PERIOD_CLOSED
        assert _snapshot(db) == before_replay
    return entity
