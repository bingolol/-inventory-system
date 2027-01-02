"""Pin only two named typed response consumers and the real AST mutation path."""
from copy import deepcopy

import pytest

from tests.unit.test_api_response_keys import (
    REPO_ROOT,
    _backend_contract,
    _frontend_calls,
    _normalize_path,
    _read_key_mismatch,
    _source_read_keys,
)

QUALIFICATION = "frontend/src/components/QualificationFacts.vue#request#resolveQualification"
INVENTORY = "frontend/src/components/InventoryAdjustmentDialog.vue#readDetail#readAdjustment"
CASES = (
    (QUALIFICATION, "/api/accounts/{}/qualification", "QualificationAssessmentOut",
     "raw?.ref_date", "raw?.qa_missing_qualification_date", "qa_missing_qualification_date"),
    (INVENTORY, "/api/inventory/{}/adjustments/{}", "InventoryAdjustmentReadOut",
     "detail.value=decodeDetail(result,productId,id)", "detail.value=decodeDetail(result.qa_missing_inventory_detail,productId,id)",
     "qa_missing_inventory_detail"),
)
SCHEMAS = {
    "QualificationAssessmentOut": {
        "status": "string", "ref_date": "string", "caliber": "string", "employee_count": "integer|null",
        "total_assets": "string|null", "industry_restricted": "boolean|null", "small_micro_declared": "boolean|null",
        "reject_reason": "string", "missing_fields": "array", "conflict_notes": "array", "sources": "array",
    },
    "QualificationSourceOut": {
        "fact_id": "integer", "caliber": "string", "year": "integer", "quarter": "integer|null",
        "source_file": "string|null", "source_location": "string|null", "verify_status": "string",
    },
    "InventoryAdjustmentReadOut": {
        "found": "boolean", "original_receipt": "#InventoryAdjustmentOriginalReceiptOut",
        "current": "#InventoryAdjustmentCurrentOut",
    },
    "InventoryAdjustmentOriginalReceiptOut": {
        "adjustment_id": "integer", "stock_move_id": "integer", "product_id": "integer", "adjust_date": "string",
        "delta": "string", "direction": "string", "amount": "string", "target_quantity": "string|null",
        "transition_voucher_id": "integer", "approval_voucher_id": "integer|null", "approval_date": "string|null",
        "original_facts_available": "boolean",
    },
    "InventoryAdjustmentCurrentOut": {
        "quantity": "string", "total_value": "string", "average_cost": "string", "reversed": "boolean",
        "posting_status": "string", "approval_voucher_id": "integer|null", "approval_date": "string|null",
    },
}


def _types(shape):
    if "anyOf" in shape:
        return set.union(*(_types(item) for item in shape["anyOf"]))
    if "$ref" in shape:
        return {"#" + shape["$ref"].split("/")[-1]}
    return {shape["type"]}


def _field(schema, field, wire):
    assert field in schema["required"] and field in schema["properties"]
    assert _types(schema["properties"][field]) == set(wire.split("|"))


@pytest.fixture(scope="module")
def _actual():
    from main import app

    calls, unresolved = _frontend_calls()
    fields, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, fields, children


@pytest.mark.parametrize("site,route,root,original,mutation,bad_key", CASES, ids=("qualification", "inventory"))
def test_exact_named_response_route_and_source_schema_mutations(_actual, site, route, root, original, mutation, bad_key):
    document, calls, unresolved, fields, children = _actual
    call, = [row for row in calls if row[5] == site]
    rel, line, func, method, endpoint, _ = call
    assert (method, endpoint) == ("GET", route)
    assert f"{site} -> GET {route}" in unresolved
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(original) == 1
    changed = source.replace(original, mutation, 1)
    assert bad_key in _source_read_keys(changed, line, func, True)
    assert _read_key_mismatch(fields, children, (method, endpoint), bad_key) == bad_key

    path, = [path for path in document["paths"] if _normalize_path(path) == route]
    shape = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert _types(shape) == {"#" + root}
    definitions = document["components"]["schemas"]
    names = ("QualificationAssessmentOut", "QualificationSourceOut") if root == "QualificationAssessmentOut" else (
        "InventoryAdjustmentReadOut", "InventoryAdjustmentOriginalReceiptOut", "InventoryAdjustmentCurrentOut")
    for name in names:
        schema = definitions[name]
        assert set(schema["properties"]) == set(SCHEMAS[name])
        for field, wire in SCHEMAS[name].items():
            _field(schema, field, wire)
            for missing in (True, False):
                mutated = deepcopy(schema)
                if missing:
                    del mutated["properties"][field]
                else:
                    mutated["properties"][field] = {"type": "object"}
                with pytest.raises(AssertionError):
                    _field(mutated, field, wire)
    if root == "QualificationAssessmentOut":
        assert _types(definitions[root]["properties"]["sources"]["items"]) == {"#QualificationSourceOut"}
    else:
        assert root == "InventoryAdjustmentReadOut"
        assert _types(definitions[root]["properties"]["original_receipt"]) == {"#InventoryAdjustmentOriginalReceiptOut"}
        assert _types(definitions[root]["properties"]["current"]) == {"#InventoryAdjustmentCurrentOut"}
