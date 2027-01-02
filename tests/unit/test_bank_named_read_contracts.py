"""Precise review tests for two named bank-list consumers only.

The existing parser still marks propagation through decodeFields unresolved.
No scanner, baseline, numbered call or dynamic statement response is ignored.
"""
from copy import deepcopy

import pytest
from tests.unit.test_api_response_keys import (
    REPO_ROOT,
    _backend_contract,
    _frontend_calls,
    _normalize_path,
    _read_key_mismatch,
    _read_keys_for_call,
    _source_read_keys,
)

ROUTE = "/api/bank-accounts"
FIELDS = {"items": "array", "items.*.id": "integer",
          "items.*.bank_name": "string", "items.*.account_number": "string"}
CASES = (
    ("BankAccounts", {**FIELDS, "items.*.balance": "string", "items.*.description": "string"}),
    ("BankReconcile", FIELDS),
)


def _resolve(spec, shape):
    if "$ref" not in shape:
        return shape
    ref = shape["$ref"]
    prefix = "#/components/schemas/"
    assert ref.startswith(prefix)
    return _resolve(spec, spec["components"]["schemas"][ref[len(prefix):]])


def _at(spec, shape, field):
    for key in field.split("."):
        shape = _resolve(spec, shape)
        if key == "*":
            assert shape.get("type") == "array" and "items" in shape, field
            shape = shape["items"]
        else:
            assert key in shape.get("properties", {}), field
            shape = shape["properties"][key]
    return _resolve(spec, shape)


def _schema(spec):
    path, = [path for path in spec["paths"] if _normalize_path(path) == ROUTE]
    return spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


def _field(spec, shape, field, wire):
    assert _at(spec, shape, field).get("type") == wire, field


@pytest.fixture(scope="module")
def actual_bank_read_inputs():
    from main import app

    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children


@pytest.mark.parametrize("view,consumed", CASES, ids=("BankAccounts", "BankReconcile"))
def test_group4_known_bank_list_consumers(view, consumed, actual_bank_read_inputs):
    spec, calls, unresolved, roots, children = actual_bank_read_inputs
    site = f"frontend/src/views/{view}.vue#request#getBankAccounts"
    call, = [row for row in calls if row[5] == site]
    rel, line, func, method, endpoint, _ = call
    assert (method, endpoint) == ("GET", ROUTE)
    assert f"{site} -> GET {ROUTE}" in unresolved
    # The existing decoder and actual component tests cover the propagated
    # fields. Keep the real parser's unresolved marker visible.
    assert {row[2] for row in _read_keys_for_call(*call[:5])} == {"<未解析响应传递>"}

    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    correct = "decodeFields(result, {items:"
    assert source.count(correct) == 1
    wrong = source.replace(correct, "decodeFields(result.invalid_accounts_envelope, {items:", 1)
    reads = _source_read_keys(wrong, line, func, rel.endswith(".vue"))
    assert "invalid_accounts_envelope" in reads
    assert _read_key_mismatch(roots, children, (method, endpoint), "invalid_accounts_envelope") == "invalid_accounts_envelope"

    schema = _schema(spec)
    assert _resolve(spec, schema)["type"] == "object"
    for key, wire in consumed.items():
        _field(spec, schema, key, wire)
        for missing in (True, False):
            changed = deepcopy(spec)
            root = _schema(changed)
            path = key.split(".")
            parent = _at(changed, root, ".".join(path[:-1])) if len(path) > 1 else _resolve(changed, root)
            props = parent["properties"]
            if missing:
                del props[path[-1]]
            else:
                props[path[-1]] = {"type": "boolean"}
            with pytest.raises(AssertionError):
                _field(changed, root, key, wire)
