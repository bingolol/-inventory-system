"""Six named unresolved consumers; actual component/HTTP tests supply the deeper proof.

This does not change scanner rules or certify anonymous calls.  The parser's
local binding and the actual registered wire schema remain independently
testable, including concrete wrong-key mutations.
"""
from copy import deepcopy

import pytest

from tests.unit.test_api_response_keys import (
    REPO_ROOT, _backend_contract, _frontend_calls, _normalize_path,
    _read_keys_for_call, _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_member_attachment_read_contracts import _resolve, _wire_types


ASSET = "frontend/src/components/FixedAssetsTab.vue#"
MCP = "frontend/src/components/McpAccessPanel.vue#"
BANK_ACCOUNT_FIELDS = {"items": "array", "total": "integer",
                       "items.*.id": "integer", "items.*.account_id": "integer",
                       "items.*.bank_name": "string", "items.*.account_number": "string"}
ASSET_FIELDS = {"items": "array", "total": "integer",
                "items.*.id": "integer", "items.*.account_id": "integer",
                "items.*.status": "string"}
BANK_MOVEMENT_FIELDS = {
    "items": "array", "total": "integer", "items.*.id": "integer",
    "items.*.account_id": "integer", "items.*.bank_account_id": "integer",
    "items.*.related_entity_type": "null|string",
    "items.*.related_entity_id": "integer|null", "items.*.transaction_type": "string",
    "items.*.amount": "string", "items.*.transaction_date": "string",
    "items.*.is_reversed": "boolean",
    "items.*.source_authority.status": "string",
    "items.*.source_authority.voucher_id": "integer|null",
    "items.*.source_authority.source_refs": "array",
    "items.*.source_authority.source_refs.*.entity_type": "string",
    "items.*.source_authority.source_refs.*.entity_id": "integer",
}
PAIR_FIELDS = {"pairing_id": "string", "account_id": "integer", "ledger_uid": "string",
               "client_name": "string", "access": "string", "status": "string"}

CASES = (
    (ASSET + "showDispose#getBankAccounts", ("GET", "/api/bank-accounts"),
     BANK_ACCOUNT_FIELDS, "decodePage(raw,{label:'处置到账银行'})",
     "decodePage(raw.invalid_bank_rows,{label:'处置到账银行'})", "invalid_bank_rows"),
    (ASSET + "confirmDispose#getFixedAssets", ("GET", "/api/fixed-assets"),
     ASSET_FIELDS, "params=>fixedAssetsApi.getFixedAssets({...params,status:'报废'},scope.binding)",
     "async params=>{const page=await fixedAssetsApi.getFixedAssets({...params,status:'报废'},scope.binding);"
     "return page.invalid_asset_rows}", "invalid_asset_rows"),
    (ASSET + "confirmDispose#getBankTransactions", ("GET", "/api/bank-transactions"),
     BANK_MOVEMENT_FIELDS, "params=>bankTransactionsApi.getBankTransactions(form.bank_account_id,params,scope.binding)",
     "async params=>{const page=await bankTransactionsApi.getBankTransactions(form.bank_account_id,params,scope.binding);"
     "return page.invalid_movement_rows}", "invalid_movement_rows"),
    (MCP + "reload#listPairings", ("GET", "/api/mcp-access"),
     {"items": "array", **{f"items.*.{key}": wire for key, wire in PAIR_FIELDS.items()}},
     "new Set(result.items.map(row=>row.pairing_id))",
     "new Set(result.items.map(row=>row.invalid_pairing_id))", "items.invalid_pairing_id"),
    (MCP + "startPairing#requestPairing", ("POST", "/api/mcp-access"),
     {**PAIR_FIELDS, "code": "string", "expires_at": "string"},
     "typeof result.code", "typeof result.invalid_pairing_code", "invalid_pairing_code"),
    (MCP + "approve#approvePairing", ("POST", "/api/mcp-access/{}/approve"),
     PAIR_FIELDS, "samePairing(result,expected,scope,'approved')",
     "samePairing(result.invalid_approval_row,expected,scope,'approved')", "invalid_approval_row"),
)


@pytest.fixture(scope="module")
def actual_contract():
    from main import app

    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children


def _response(spec, endpoint):
    method, route = endpoint
    path, = [path for path in spec["paths"] if _normalize_path(path) == route
             and method.lower() in spec["paths"][path]]
    return spec["paths"][path][method.lower()]["responses"]["200"]["content"]["application/json"]["schema"]


def _objects_at(spec, schema, parts):
    # For the two public list variants, prove the consumed field exists in
    # *every* branch, not merely the scanner's union-of-field-names view.
    schema = _resolve(spec, schema)
    if "anyOf" in schema and parts:
        return [shape for sub in schema["anyOf"] for shape in _objects_at(spec, sub, parts)]
    if not parts:
        return [schema]
    name, *rest = parts
    if name == "*":
        assert schema["type"] == "array"
        return _objects_at(spec, schema["items"], rest)
    assert name in schema.get("properties", {}), name
    return _objects_at(spec, schema["properties"][name], rest)


def _field(spec, endpoint, path, wire):
    nodes = _objects_at(spec, _response(spec, endpoint), path.split("."))
    assert nodes and all(_wire_types(spec, node) == set(wire.split("|")) for node in nodes), path


@pytest.mark.parametrize("site,endpoint,consumed,old,mutation,bad", CASES,
                         ids=("bank-choice", "disposed-card", "bank-movement",
                              "pair-list", "pair-request", "pair-approval"))
def test_fixed_asset_mcp_actual_named_binding_and_wire_mutations(
        actual_contract, site, endpoint, consumed, old, mutation, bad):
    spec, calls, unresolved, roots, children = actual_contract
    actual, = [call for call in calls if call[5] == site]
    rel, line, function, method, route, _ = actual
    assert (method, route) == endpoint
    assert f"{site} -> {method} {route}" in unresolved
    reads = {row[2] for row in _read_keys_for_call(*actual[:5])}
    assert roots[endpoint]
    assert not {_read_key_mismatch(roots, children, endpoint, read)
                for read in reads if "<未解析" not in read} - {None}

    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(old) == 1
    wrong = _source_read_keys(source.replace(old, mutation, 1), line, function, rel.endswith(".vue"))
    assert bad in wrong
    assert _read_key_mismatch(roots, children, endpoint, bad) == bad

    # A future schema rename, lost nested source or wrong wire type must fail
    # the manual proof.  Real authorized HTTP and actual mounted-component
    # field mutations are checked by the dedicated disposal and pairing tests.
    for path, wire in consumed.items():
        _field(spec, endpoint, path, wire)
        parts = path.split(".")
        for missing in (True, False):
            changed = deepcopy(spec)
            parents = _objects_at(changed, _response(changed, endpoint), parts[:-1])
            # A list item may itself be the public status union; change one
            # actual branch only so a union-of-properties check cannot pass.
            parent = parents[0]
            if "anyOf" in parent:
                parent = _resolve(changed, parent["anyOf"][0])
            props = parent["properties"]
            if missing:
                del props[parts[-1]]
            else:
                props[parts[-1]] = {"type": "object"}
            with pytest.raises(AssertionError):
                _field(changed, endpoint, path, wire)


def test_public_grant_list_schema_declares_only_state_specific_public_fields(actual_contract):
    spec, *_ = actual_contract
    schema = _resolve(spec, _response(spec, ("GET", "/api/mcp-access")))
    assert set(schema["properties"]) == {"items"}
    assert schema["additionalProperties"] is False
    items = _objects_at(spec, schema, ["items"])[0]
    branches = [_resolve(spec, branch) for branch in items["items"]["anyOf"]]
    assert len(branches) == 2
    seen = set()
    for branch in branches:
        props = branch["properties"]
        status = props["status"]
        if status.get("const") == "approved":
            assert set(props) == set(PAIR_FIELDS) | {"launch_config"}
            assert props["launch_config"]["type"] == "null"
            seen.add("approved")
        else:
            assert set(props) == set(PAIR_FIELDS)
            assert set(status["enum"]) == {"pending", "expired", "revoked"}
            seen.update(status["enum"])
        assert set(branch["required"]) == set(props)
        assert branch["additionalProperties"] is False
    assert seen == {"pending", "approved", "expired", "revoked"}
