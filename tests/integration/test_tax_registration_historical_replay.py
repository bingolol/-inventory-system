"""A converted tax registration must replay its actual original declaration."""
from decimal import Decimal

import pytest

import models
from helpers import headers
from models_finance import IncomeTaxDeclaration, TaxPaymentRegistration
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_tax_payment_registration import (
    _seed_income_tax_declaration, _register_convert_ready, _convert, CONVERT_READY_FIELDS,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("history", ("equal_amount_other_version", "missing_payment",
                                     "missing_registration", "same_missing_id", "both_unknown"))
def test_converted_tax_registration_requires_actual_original_version(client, db, fresh_tables, history):
    period = "2026-Q3"
    old = _seed_income_tax_declaration(client, db, period, "87.84", declared_date="2026-10-15")
    registration = _register_convert_ready(client, tax_period=period, amount_l1="87.84",
                                            **dict(CONVERT_READY_FIELDS, **old))
    rid = registration["id"]
    first = _convert(client, rid)
    assert first.status_code == 200, first.text
    pid = first.json()["data"]["payment_id"]
    db.expire_all()
    assert db.get(models.Payment, pid).tax_declaration_id == old["declaration_id"]
    assert db.get(TaxPaymentRegistration, rid).declaration_id == old["declaration_id"]
    revised = _seed_income_tax_declaration(client, db, period, "87.84", declared_date="2026-10-24",
                                           supersedes_id=old["declaration_id"])
    old_id, new_id = old["declaration_id"], revised["declaration_id"]
    assert old_id != new_id
    assert db.get(IncomeTaxDeclaration, old_id).tax_supplement_l1 == Decimal("87.84")
    assert db.get(IncomeTaxDeclaration, new_id).tax_supplement_l1 == Decimal("87.84")
    before = _physical_snapshot(db.get_bind())
    same = _convert(client, rid)
    assert same.status_code == 200 and same.json()["data"]["idempotent_replay"], same.text
    assert same.json()["data"]["payment_id"] == pid
    assert _physical_snapshot(db.get_bind()) == before
    # The distinct equally-valued current filing has no authority to replace
    # the original payment link. Only the separately initialized history copy
    # represents the bad imported fact; the real original is immutable.
    payment = db.get(models.Payment, pid)
    registration = db.get(TaxPaymentRegistration, rid)
    # A current declaration having an equal amount proves neither a link nor
    # that the older original belongs to this account/tax/period.
    old_refs = {
        "equal_amount_other_version": (old_id, new_id),
        "missing_payment": (old_id, None),
        "missing_registration": (None, old_id),
        "same_missing_id": (new_id + 10000, new_id + 10000),
        "both_unknown": (None, None),
    }
    reg_ref, pay_ref = old_refs[history]
    db.load_history((registration, {"declaration_id": reg_ref}),
                    (payment, {"tax_declaration_id": pay_ref}))
    assert db.get(TaxPaymentRegistration, rid).declaration_id == reg_ref
    assert db.get(models.Payment, pid).tax_declaration_id == pay_ref
    # The historical fixture changes database identity. Establish a real
    # test-client session in that copy before measuring business writes.
    authenticated = client.get("/api/accounts", headers=headers())
    assert authenticated.status_code == 200, authenticated.text
    before = _physical_snapshot(db.get_bind())
    response = _convert(client, rid)
    assert response.status_code == 409, (response.status_code, response.text, old_id, new_id)
    assert response.json()["error"]["code"] == "DATA_INTEGRITY_ERROR", response.text
    assert _physical_snapshot(db.get_bind()) == before

    # Refusing a posting action must never hide or correct the existing
    # historical paid evidence. The original registered row stays readable.
    historical = client.get("/api/tax/payment-registrations",
                            params={"status": "converted"}, headers=headers())
    assert historical.status_code == 200, historical.text
    row = next(row for row in historical.json() if row["id"] == rid)
    assert row["payment_id"] == pid and row["declaration_id"] == reg_ref
    assert Decimal(str(row["amount_l1"])) == Decimal("87.84")
    assert _physical_snapshot(db.get_bind()) == before


def test_iit_registration_keeps_versionless_evidence_without_enabling_new_payment(client, db, fresh_tables):
    from types import SimpleNamespace

    from services.tax_declaration_versions import registration_payment_version_matches
    from tests.integration.test_tax_payment_registration import _register

    registered = _register_convert_ready(
        client, tax_type="iit", tax_period="2026-06", amount_l1="87.84",
        **CONVERT_READY_FIELDS,
    )
    rid = registered["id"]
    assert registered["verification_status"] == "verified"
    assert registered["declaration_id"] is None and registered["payment_id"] is None
    before = _physical_snapshot(db.get_bind())
    unsupported = _convert(client, rid)
    assert unsupported.status_code == 422, unsupported.text
    assert unsupported.json()["error"]["code"] == "TAX_PAYMENT_UNSUPPORTED"
    assert _physical_snapshot(db.get_bind()) == before

    # Pure version-proof predicate only: IIT has no declaration-version
    # model, so a historical payment with no link is not rejected for that
    # reason alone. This is not a fabricated successful IIT posting.
    row = db.get(TaxPaymentRegistration, rid)
    assert registration_payment_version_matches(db, row, SimpleNamespace(tax_declaration_id=None))

    income_tax = _seed_income_tax_declaration(client, db, "2026-Q2", "87.84")
    reference = income_tax["declaration_id"]
    assert not registration_payment_version_matches(db, row, SimpleNamespace(tax_declaration_id=reference))
    before = _physical_snapshot(db.get_bind())
    invalid = _register(
        client, tax_type="iit", tax_period="2026-06", amount_l1="87.84",
        declaration_id=reference, declared_source_evidence="合成非IIT原申报",
    )
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _physical_snapshot(db.get_bind()) == before
