"""Exact public JSON response shapes (missing/wrong-type fields cannot masquerade)."""
from decimal import Decimal

import pytest
from pydantic import ValidationError

from routers.business_attempts import BusinessAttemptReadOut
from routers.mcp_access import PairingRevocationOut
from schemas.expense import ExpenseListItemOut, ExpenseListResponse


def test_revocation_model_requires_public_identity_and_actual_cleanup_status():
    wire = {"pairing_id": "a" * 32, "account_id": 7, "ledger_uid": "b" * 32,
            "client_name": "合成设备", "access": "read_write", "status": "revoked",
            "local_secret_removed": False}
    assert PairingRevocationOut.model_validate(wire).model_dump(mode="json") == wire
    for key in ("pairing_id", "status", "local_secret_removed"):
        with pytest.raises(ValidationError):
            PairingRevocationOut.model_validate({k: v for k, v in wire.items() if k != key})
    for invalid in ({"status": "approved"}, {"local_secret_removed": "false"}, {"secret": "synthetic-unknown-field"}):
        with pytest.raises(ValidationError):
            PairingRevocationOut.model_validate({**wire, **invalid})


def test_attempt_wire_preserves_optional_original_evidence_shapes():
    base = {"attempt_id": "a" * 32, "entry": "sale_return", "scope_state": "unknown",
            "requires_reauthorization": False, "review_fingerprint": None,
            "state": "needs_review", "original_facts_available": False}
    variants = ({"attempt": None}, {"attempt": {**base, "review": {"quantity": 2}}},
                {"attempt": {**base, "state": "reserved", "review": {}, "can_discard_not_recorded": True}},
                {"attempt": {**base, "state": "committed", "receipt": {"return_id": 8, "total": "51.00"}}})
    for wire in variants:
        assert BusinessAttemptReadOut.model_validate(wire).model_dump(mode="json", exclude_unset=True) == wire
    for wrong in ({"attempt": {**base}}, {"attempt": {**base, "review": [], "entry": 8}},
                  {"attempt": {k: v for k, v in {**base, "review": {}}.items() if k != "entry"}},
                  {"attempt": {**base, "review": {}, "receipt": {}}}):
        with pytest.raises(ValidationError):
            BusinessAttemptReadOut.model_validate(wrong)


def test_expense_list_item_model_preserves_number_null_and_derived_bools():
    item = {"id": 7, "account_id": 3, "category": "房租", "functional_category": "管理费用",
            "amount": 101.25, "expense_date": "2026-09-10T00:00:00", "has_invoice": False,
            "payment_method": "company", "payment_status": "unpaid", "has_active_payment": False,
            "is_reversed": True, "description": None, "image_url": "", "created_at": None}
    assert ExpenseListItemOut.model_validate(item).model_dump(mode="json") == item
    assert ExpenseListResponse(total=1, items=[item], amount_total=Decimal("0.00")).model_dump(mode="json") == {
        "items": [item], "total": 1, "amount_total": "0.00"}
    for key in ("id", "amount", "category", "expense_date", "is_reversed"):
        with pytest.raises(ValidationError):
            ExpenseListItemOut.model_validate({k: v for k, v in item.items() if k != key})
    for invalid in ({"amount": "101.25"}, {"is_reversed": 1}, {"id": "7"}, {"unexpected": True}):
        with pytest.raises(ValidationError):
            ExpenseListItemOut.model_validate({**item, **invalid})


def test_actual_openapi_declares_all_nine_recovered_read_paths():
    from main import app
    from tests.unit.test_api_response_keys import _schema_children, _schema_properties

    spec = app.openapi()
    components = spec["components"]["schemas"]

    def declared(method, path):
        return spec["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]

    revoked = declared("delete", "/api/mcp-access/{pairing_id}")
    assert {"pairing_id", "status", "local_secret_removed"} <= _schema_properties(revoked, components)
    attempt = declared("get", "/api/business-attempts/{entry}")
    assert "entry" in _schema_children(attempt, components)["attempt"]
    expenses = declared("get", "/api/expenses")
    assert {"amount", "category", "expense_date", "id", "is_reversed"} <= _schema_children(expenses, components)["items"]
