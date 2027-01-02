"""Only the named source-focus receipt/payment reads, not create or list paths."""
from copy import deepcopy

import pytest

from tests.unit.test_api_response_keys import (
    KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _backend_contract, _frontend_calls,
    _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response


CASES = (
    ("getReceipt", "receipt", "receipts", "null|string"),
    ("getPayment", "payment", "payments", "string"),
)


@pytest.fixture(scope="module")
def actual_inputs():
    from main import app

    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children


@pytest.mark.parametrize("name,kind,plural,kind_wire", CASES, ids=("receipt-source", "payment-source"))
def test_named_fund_source_reads_use_actual_exact_route_and_fields(actual_inputs, name, kind, plural, kind_wire):
    spec, calls, unresolved, roots, children = actual_inputs
    site = f"frontend/src/views/FundTransactions.vue#request#{name}"
    endpoint = ("GET", f"/api/{plural}/{{}}")
    actual, = [call for call in calls if call[5] == site]
    rel, line, function, method, route, _ = actual
    assert (method, route) == endpoint
    identity = f"{site} -> {method} {route}"
    assert identity in unresolved
    assert identity in KNOWN_UNRESOLVED_CALLS
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    original = f"return await {plural}Api.{name}(sourceFocusId.value, scope)"
    # Mutate the named real request branch, not a free-standing fake consumer.
    assert source.count(original) == 1
    bad = "invalid_fund_original"
    wrong = source.replace(original, f"{{ const result=await {plural}Api.{name}(sourceFocusId.value, scope); return result.{bad} }}", 1)
    reads = _source_read_keys(wrong, line, function, True)
    assert bad in reads
    assert _read_key_mismatch(roots, children, endpoint, bad) == bad

    consumed = {"id": "integer", "account_id": "integer", f"{kind}_date": "string",
                "amount": "string", "description": "string", f"{kind}_type": kind_wire}
    root, = _objects_at(spec, _response(spec, endpoint), [])
    other = "payment" if kind == "receipt" else "receipt"
    assert f"{other}_date" not in root["properties"]
    assert f"{other}_type" not in root["properties"]
    for key, wire in consumed.items():
        _field(spec, endpoint, key, wire)
        for missing in (True, False):
            changed = deepcopy(spec)
            parent, = _objects_at(changed, _response(changed, endpoint), [])
            if missing:
                del parent["properties"][key]
            else:
                parent["properties"][key] = {"type": "object"}
            with pytest.raises(AssertionError):
                _field(changed, endpoint, key, wire)
