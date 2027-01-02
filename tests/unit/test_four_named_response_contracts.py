"""Four specific reviewed call sites; real wire and mounted owners pin their fields."""
from copy import deepcopy

import pytest

from tests.unit.test_api_response_keys import (
    KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _backend_contract, _frontend_calls,
    _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response

TOTALS = {key: "number" for key in (
    "total_amount", "paid_amount", "remaining_amount", "pending_repayment_amount", "remaining_after_pending")}
UNALLOCATED = {f"*.{key}": kind for key, kind in {
    "id": "integer", "account_id": "integer", "advance_id": "integer|null",
    "bank_account_id": "integer|null", "bank_transaction_id": "integer|null",
    "repayment_date": "string", "description": "string", "warnings": "array",
    "warnings.*": "string", "is_reversed": "boolean", "allocation_status": "string", "amount": "string",
}.items()}
PERSONAL = {"id": "integer", "account_id": "integer", "type": "string", "category": "string",
            "amount": "string", "date": "string", "description": "string"}
EXPENSE = {"success": "boolean", "operation": "string", "entity_type": "string", "entity_id": "integer",
           "data.id": "integer", "data.account_id": "integer", "data.request_id": "null|string"}
CASES = (
    ("frontend/src/views/PersonalAdvances.vue#request#getPersonalAdvanceTotals",
     ("GET", "/api/personal-advances/totals"), TOTALS,
     "await advancesApi.getPersonalAdvanceTotals(scope)",
     "{ const result=await advancesApi.getPersonalAdvanceTotals(scope);return result.invalid_advance_totals }",
     "invalid_advance_totals"),
    ("frontend/src/views/PersonalAdvances.vue#request#getUnallocatedRepayments",
     ("GET", "/api/personal-advances/repayments/unallocated"), UNALLOCATED,
     "await advancesApi.getUnallocatedRepayments(scope)",
     "{ const result=await advancesApi.getUnallocatedRepayments(scope);return result.invalid_unallocated }",
     "invalid_unallocated"),
    ("frontend/src/views/Personal.vue#createPersonalWithAttachment#createPersonalTransaction",
     ("POST", "/api/personal"), PERSONAL,
     "const result=await personalApi.createPersonalTransaction(payload,scope)",
     "const result=await personalApi.createPersonalTransaction(payload,scope);const bad=result.invalid_personal_original",
     "invalid_personal_original"),
    ("frontend/src/views/Expenses.vue#createExpenseWithConfirm#createExpense",
     ("POST", "/api/expenses"), EXPENSE,
     "return await expensesApi.createExpense(data, scope)",
     "const r=await expensesApi.createExpense(data, scope);return r.invalid_expense_receipt",
     "invalid_expense_receipt"),
)


@pytest.fixture(scope="module")
def actual_inputs():
    from main import app

    calls, unresolved = _frontend_calls()
    roots, children, unresolved_endpoints, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children, unresolved_endpoints


@pytest.mark.parametrize("site,endpoint,consumed,source_call,mutation,bad", CASES,
                         ids=("advance-totals", "unallocated-originals", "personal-receipt", "expense-receipt"))
def test_four_named_actual_routes_and_fields(actual_inputs, site, endpoint, consumed, source_call, mutation, bad):
    spec, calls, unresolved, roots, children, unresolved_endpoints = actual_inputs
    actual, = [call for call in calls if call[5] == site]
    rel, line, function, method, route, _ = actual
    assert (method, route) == endpoint
    exact = f"{site} -> {method} {route}"
    assert exact in unresolved
    assert exact in KNOWN_UNRESOLVED_CALLS
    assert endpoint not in unresolved_endpoints
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(source_call) == 1
    mutated = _source_read_keys(source.replace(source_call, mutation, 1), line, function, True)
    assert bad in mutated
    assert _read_key_mismatch(roots, children, endpoint, bad) == bad
    for key, wire in consumed.items():
        _field(spec, endpoint, key, wire)
        parts = key.split(".")
        for missing in (True, False):
            changed = deepcopy(spec)
            parent, = _objects_at(changed, _response(changed, endpoint), parts[:-1])
            if parts[-1] == "*":
                if missing:
                    del parent["items"]
                    assert "items" not in parent
                else:
                    parent["items"] = {"type": "object"}
                    assert parent["items"]["type"] == "object"
            elif missing:
                del parent["properties"][parts[-1]]
                assert parts[-1] not in parent["properties"]
            else:
                parent["properties"][parts[-1]] = {"type": "object"}
                assert parent["properties"][parts[-1]]["type"] == "object"
            with pytest.raises((AssertionError, KeyError)):
                _field(changed, endpoint, key, wire)
