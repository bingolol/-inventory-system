"""Six named opening response bindings with exact wire and wrong-field controls.

No scanner behavior is changed. Cross-function unknown markers remain explicit.
Only these named points are paired with the guarded actual HTTP/mounted tests.
"""
from copy import deepcopy

import pytest

from tests.unit import test_api_response_keys as api
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _response
from tests.unit.test_member_attachment_read_contracts import _resolve, _wire_types

PREFIX = "frontend/src/components/OpeningBalanceTab.vue#"
DETAIL = ("GET", "/api/opening-balances/{}")
CREATE = ("POST", "/api/opening-balances")
PREVIEW = ("POST", "/api/opening-balances/preview")
BANK = ("GET", "/api/bank-accounts")
TRANSFER = "<未解析响应传递>"
MONEY = ("cash_balance", "bank_balance", "accounts_receivable", "inventory_value",
         "fixed_assets_original", "accumulated_depreciation", "intangible_assets_original",
         "accumulated_amortization", "accounts_payable", "tax_payable", "long_term_borrowings",
         "paid_in_capital", "retained_earnings")
TOTALS = ("bank_balance", "inventory_value", "total_assets", "total_liabilities", "total_equity")
DETAIL_FIELDS = {
    "id": "integer", "account_id": "integer", "date": "null|string",
    "journal_move_id": "integer|null", "bank_allocation_status": "null|string",
    "bank_allocation_evidence_status": "string", "bank_items": "array",
    "bank_items.*.allocation_id": "integer", "bank_items.*.bank_account_id": "integer",
    "bank_items.*.amount": "string",
    **{key: "integer|number|null" for key in MONEY},
}
WIRE = {
    DETAIL: DETAIL_FIELDS,
    CREATE: {
        "success": "boolean", "operation": "string", "entity_type": "string", "entity_id": "integer",
        "data": "object", "data.existing_fact_readback": "boolean",
        **{"data." + key: value for key, value in DETAIL_FIELDS.items()},
    },
    BANK: {"items": "array", "items.*.id": "integer", "items.*.account_id": "integer",
           "items.*.bank_name": "string", "items.*.account_number": "string"},
    PREVIEW: {
        "date": "string", "action": "string", "can_apply": "boolean", "requires_confirm": "boolean",
        "balanced": "boolean", "has_existing": "boolean", "review": "object|null",
        "review.account_id": "integer", "review.ledger_uid": "string",
        "review.expected_current_ids": "array", "review.expected_current_ids.*": "integer",
        "review.expected_preview_fingerprint": "string",
        "existing_openings": "array", "existing_openings.*.id": "integer", "existing_openings.*.date": "string",
        "existing_openings.*.bank_balance": "null|string", "existing_openings.*.inventory_value": "null|string",
        "before": "object|null", "after": "object", "changes": "object|null",
        "after.date": "string", "after.bank_items": "array",
        "after.bank_items.*.bank_account_id": "integer", "after.bank_items.*.amount": "string",
        "impact": "object|null", "impact_summary": "null|string",
        "blocked_reasons": "array", "blocked_reasons.*.message": "string",
        "check_failures": "array", "check_failures.*.message": "string",
        "affected_periods": "array", "affected_periods.*": "string",
        **{f"before.opening_{key}": "null|string" for key in TOTALS},
        **{f"after.{key}": "null|string" for key in TOTALS},
        **{f"changes.{key}": "null|string" for key in TOTALS},
        **{f"{part}.inventory_quantity": "null|string" for part in ("before", "after", "changes")},
        **{key: "null|string" for key in ("total_assets", "total_liabilities", "total_equity")},
    },
}
CASES = (
    ("confirmBinding#getOpeningBalanceById", DETAIL, {TRANSFER, "id"},
     "reread?.id===id&&sourceMatches", "reread?.not_a_contract_opening_id===id&&sourceMatches", "not_a_contract_opening_id"),
    ("readCreatedOpening#getOpeningBalanceById", DETAIL, {TRANSFER, "id", "journal_move_id"},
     "detail?.id===id&&matches", "detail?.not_a_contract_opening_id===id&&matches", "not_a_contract_opening_id"),
    ("confirmCorrection#createOpeningBalance", CREATE, {TRANSFER},
     "readCreatedOpening(current,response,payload,'期初更正成功')",
     "readCreatedOpening(current,response.not_a_contract_creation_receipt,payload,'期初更正成功')", "not_a_contract_creation_receipt"),
    ("handleSave#createOpeningBalance", CREATE, {TRANSFER},
     "readCreatedOpening(current,response,payload,'保存成功')",
     "readCreatedOpening(current,response.not_a_contract_creation_receipt,payload,'保存成功')", "not_a_contract_creation_receipt"),
    ("previewCorrection#previewOpeningCorrection", PREVIEW, {TRANSFER, "<未解析响应跨作用域>", "can_apply"},
     "result.can_apply===true && !reviewedCorrection", "result.not_a_contract_can_apply===true && !reviewedCorrection",
     "not_a_contract_can_apply"),
    ("request#getBankAccounts", BANK, {TRANSFER},
     "decodeFields(raw,{items:'array'}", "decodeFields(raw.not_a_contract_bank_page,{items:'array'}", "not_a_contract_bank_page"),
)


@pytest.fixture(scope="module")
def actual_opening_contract():
    from main import app

    calls, unresolved = api._frontend_calls()
    fields, children, endpoints, routes = api._backend_contract()
    return app.openapi(), calls, unresolved, fields, children, endpoints, routes


@pytest.mark.parametrize("name,endpoint,expected,old,mutation,bad", CASES, ids=[row[0] for row in CASES])
def test_exact_opening_named_source_mutation(actual_opening_contract, name, endpoint, expected, old, mutation, bad):
    _spec, calls, unresolved, fields, children, endpoints, _routes = actual_opening_contract
    label = PREFIX + name
    actual, = [call for call in calls if call[5] == label]
    rel, line, function, method, route, _site = actual
    assert (method, route) == endpoint
    exact = f"{label} -> {method} {route}"
    assert exact in unresolved and exact in api.KNOWN_UNRESOLVED_CALLS
    assert endpoint not in endpoints and fields[endpoint]
    reads = {item[2] for item in api._read_keys_for_call(*actual[:5])}
    assert reads == expected
    assert not {api._read_key_mismatch(fields, children, endpoint, key)
                for key in reads if "<未解析" not in key} - {None}
    source = (api.REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(old) == 1
    wrong = api._source_read_keys(source.replace(old, mutation, 1), line, function, vue=True)
    assert bad in wrong, wrong
    assert api._read_key_mismatch(fields, children, endpoint, bad) == bad



def test_binding_write_receipt_stays_directly_resolved(actual_opening_contract):
    _spec, calls, unresolved, fields, children, endpoints, _routes = actual_opening_contract
    label = PREFIX + "confirmBinding#bindOpeningBankAllocations"
    actual, = [call for call in calls if call[5] == label]
    endpoint = ("POST", "/api/opening-balances/{}/bind-banks")
    assert actual[3:5] == endpoint
    exact = f"{label} -> {endpoint[0]} {endpoint[1]}"
    assert exact not in unresolved and exact not in api.KNOWN_UNRESOLVED_CALLS
    assert endpoint not in endpoints
    reads = {item[2] for item in api._read_keys_for_call(*actual[:5])}
    assert reads == {"bank_allocation_status", "bank_items", "bank_items.allocation_id",
                     "bank_items.amount", "bank_items.bank_account_id", "idempotent_replay",
                     "opening_id", "opening_reversed"}
    assert {api._read_key_mismatch(fields, children, endpoint, key) for key in reads} == {None}

def _schema_at(spec, schema, parts):
    """Only unwrap explicit null + one object for conditional preview branches."""
    schema = _resolve(spec, schema)
    if not parts:
        return schema
    if "anyOf" in schema:
        members = [_resolve(spec, member) for member in schema["anyOf"]]
        concrete = [member for member in members if member.get("type") != "null"]
        assert len(members) == 2 and len(concrete) == 1 and concrete[0].get("type") == "object"
        schema = concrete[0]
    name, *rest = parts
    if name == "*":
        assert schema.get("type") == "array" and "items" in schema
        return _schema_at(spec, schema["items"], rest)
    assert name in schema.get("properties", {}) and name in schema.get("required", ()), name
    return _schema_at(spec, schema["properties"][name], rest)


def _wire_field(spec, endpoint, path, kind):
    node = _schema_at(spec, _response(spec, endpoint), path.split("."))
    assert _wire_types(spec, node) == set(kind.split("|")), path


@pytest.mark.parametrize("endpoint", tuple(WIRE), ids=["detail", "created-envelope", "bank-list", "preview"])
def test_opening_real_declared_wire_missing_and_type_mutations(actual_opening_contract, endpoint):
    spec, _calls, _unresolved, _fields, _children, endpoints, _routes = actual_opening_contract
    assert endpoint not in endpoints
    assert _wire_types(spec, _response(spec, endpoint)) == {"object"}
    for path, kind in WIRE[endpoint].items():
        _wire_field(spec, endpoint, path, kind)
        parts = path.split(".")
        for remove in (True, False):
            mutant = deepcopy(spec)
            parent = _schema_at(mutant, _response(mutant, endpoint), parts[:-1])
            if "anyOf" in parent:
                concrete = [_resolve(mutant, sub) for sub in parent["anyOf"] if _resolve(mutant, sub).get("type") != "null"]
                assert len(concrete) == 1 and len(parent["anyOf"]) == 2
                parent = concrete[0]
            leaf = parts[-1]
            container = parent if leaf == "*" else parent["properties"]
            prop = "items" if leaf == "*" else leaf
            if remove:
                del container[prop]
            else:
                container[prop] = {"type": "boolean" if kind != "boolean" else "integer"}
            with pytest.raises(AssertionError):
                _wire_field(mutant, endpoint, path, kind)
