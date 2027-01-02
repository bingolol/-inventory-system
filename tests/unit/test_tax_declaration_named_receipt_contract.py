"""Three named actual tax write receipts, only the consumed common identity is typed."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json

from pydantic import TypeAdapter, ValidationError
import pytest

from main import app
from schemas.action_receipts import TaxDeclarationWriteReceiptOut
from test_support.fastapi_routes import iter_http_routes
from tests.unit.test_api_response_keys import (
    REPO_ROOT, _backend_contract, _frontend_calls, _read_keys_for_call, _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response


CASES = (
    ("frontend/src/components/IncomeTaxDeclarationPanel.vue#save#declareIncomeTax",
     "/api/tax/income-tax-declaration", "findSavedDeclarationVersion(rows.value,result)",
     "findSavedDeclarationVersion(rows.value,result.invalid_tax_receipt)"),
    ("frontend/src/views/SurchargeDeclaration.vue#handleVatSave#declareVAT",
     "/api/tax/declare", "checkVersion('vat',scope,result,f,",
     "checkVersion('vat',scope,result.invalid_tax_receipt,f,"),
    ("frontend/src/views/SurchargeDeclaration.vue#handleSave#declareSurcharge",
     "/api/tax/surcharge-declaration", "checkVersion('surcharge',scope,result,f,",
     "checkVersion('surcharge',scope,result.invalid_tax_receipt,f,"),
)


def test_common_tax_receipt_requires_real_positive_identity_and_preserves_dynamic_meta():
    original = {"ok": True, "data": {"id": 9, "declared_at": date(2026, 7, 15),
                                     "suggestion": Decimal("0.00"), "version": {"evidence": None, "rows": [1, "x"]}}}
    same = TaxDeclarationWriteReceiptOut.model_validate(original).model_dump(mode="json")
    old = TypeAdapter(dict).dump_python(original, mode="json")
    assert json.dumps(same, sort_keys=True) == json.dumps(old, sort_keys=True)
    bad = [{}, {"data": {}}, {"ok": True, "data": {}}, {"ok": False, "data": {"id": 9}},
           {"ok": True, "data": {"id": None}}, {"ok": True, "data": {"id": "9"}},
           {"ok": True, "data": {"id": True}}, {"ok": True, "data": {"id": 0}},
           {"ok": True, "data": {"id": -1}}, {"ok": True, "data": {"id": 1.5}}]
    for answer in bad:
        with pytest.raises(ValidationError):
            TaxDeclarationWriteReceiptOut.model_validate(answer)


@pytest.fixture(scope="module")
def actual_inputs():
    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    routes = {(method, path): route for path, methods, route in iter_http_routes(app) for method in methods}
    return app.openapi(), calls, unresolved, roots, children, routes


@pytest.mark.parametrize("site,path,old,mutation", CASES, ids=("income-tax", "vat", "surcharge"))
def test_actual_tax_post_receipt_schema_and_same_binding_drift(actual_inputs, site, path, old, mutation):
    spec, calls, unresolved, roots, children, routes = actual_inputs
    endpoint = ("POST", path)
    call, = [row for row in calls if row[5] == site]
    rel, line, fn, method, route, _ = call
    assert (method, route) == endpoint
    assert f"{site} -> {method} {route}" in unresolved
    assert routes[endpoint].response_model is TaxDeclarationWriteReceiptOut
    reads = {row[2] for row in _read_keys_for_call(*call[:5])}
    assert not {_read_key_mismatch(roots, children, endpoint, read)
                for read in reads if "<未解析" not in read} - {None}
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(old) == 1
    wrong = _source_read_keys(source.replace(old, mutation, 1), line, fn, rel.endswith(".vue"))
    assert "invalid_tax_receipt" in wrong
    assert _read_key_mismatch(roots, children, endpoint, "invalid_tax_receipt") == "invalid_tax_receipt"

    for key, wire in (("ok", "boolean"), ("data", "object"), ("data.id", "integer")):
        _field(spec, endpoint, key, wire)
        parts = key.split(".")
        for missing in (True, False):
            changed = deepcopy(spec)
            parent, = _objects_at(changed, _response(changed, endpoint), parts[:-1])
            props = parent["properties"]
            if missing:
                del props[parts[-1]]
            else:
                props[parts[-1]] = {"type": "string"}
            with pytest.raises(AssertionError):
                _field(changed, endpoint, key, wire)
    data, = _objects_at(spec, _response(spec, endpoint), ["data"])
    assert set(data["required"]) == {"id"}
    assert data["additionalProperties"] is True  # existing actual tax metadata is not thrown away
    assert data["properties"]["id"]["exclusiveMinimum"] == 0
