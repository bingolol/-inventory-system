"""Four named response consumers with actual parser/typed-wire mutation controls.

No entry is removed from the unresolved response guard here. Existing component
tests and actual authorized HTTP evidence justify reviewing only these sites.
Unknown cross-scope parser markers stay explicit; never turn them into parsed
keys. A future change to local reads must be reviewed rather than silently
accepted by an old manual entry.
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

MEMBER_PREFIX = "frontend/src/components/AccountMembersPanel.vue#reload#"
DRAFT = "frontend/src/components/DraftAttachmentPicker.vue#reload#listImages"
BOUND = "frontend/src/components/ImageUpload.vue#reload#listImages"
DESCRIPTOR = ("id", "image_url", "mime_type", "filename")
ATTACHMENT_FIELDS = {"items": "array", **{f"items.*.{key}": "string" for key in DESCRIPTOR}}
# The full paths here are only the actual consumed fields, including fields
# passed to a real component or descriptor validator outside the local scope.
CASES = (
    (MEMBER_PREFIX + "listAccountMembers", "/api/accounts/{}/members", "array",
     {"*.user_id": "integer", "*.username": "string", "*.role": "string", "*.created_at": "null|string"},
     {"some", "user_id", "username", "<未解析响应跨作用域>"},
     "typeof row.username!=='string'", "typeof row.invalid_member_name!=='string'", "invalid_member_name"),
    (MEMBER_PREFIX + "listMembershipCandidates", "/api/auth/users", "object",
     {"users": "array", "users.*.id": "integer", "users.*.username": "string",
      "users.*.role": "string", "users.*.is_active": "boolean"},
     {"users", "users.id", "users.username", "users.<未解析响应跨作用域>"},
     "Number.isInteger(user.id)", "Number.isInteger(user.invalid_candidate_id)", "users.invalid_candidate_id"),
    (DRAFT, "/api/attachments/images", "object", ATTACHMENT_FIELDS,
     {"items", "items.<未解析响应传递>", "items.<未解析响应跨作用域>"},
     "Array.isArray(result?.items)", "Array.isArray(result?.invalid_draft_items)", "invalid_draft_items"),
    (BOUND, "/api/attachments/images", "object", {**ATTACHMENT_FIELDS, "legacy_pending": "boolean"},
     {"items", "items.<未解析响应传递>", "legacy_pending"},
     "typeof result.legacy_pending", "typeof result.invalid_legacy_flag", "invalid_legacy_flag"),
)


def _resolve(spec, schema):
    if "$ref" not in schema:
        return schema
    ref = schema["$ref"]
    prefix = "#/components/schemas/"
    assert ref.startswith(prefix)
    return _resolve(spec, spec["components"]["schemas"][ref[len(prefix):]])


def _wire_types(spec, schema):
    schema = _resolve(spec, schema)
    if "anyOf" in schema:
        return frozenset().union(*(_wire_types(spec, sub) for sub in schema["anyOf"]))
    assert "type" in schema and "allOf" not in schema and "oneOf" not in schema
    return frozenset({schema["type"]})


def _at(spec, schema, path):
    for key in path.split("."):
        schema = _resolve(spec, schema)
        if key == "*":
            assert schema["type"] == "array" and "items" in schema, path
            schema = schema["items"]
        else:
            assert key in schema.get("properties", {}), path
            schema = schema["properties"][key]
    return schema


def _response(spec, route):
    origin, = [path for path in spec["paths"] if _normalize_path(path) == route]
    return spec["paths"][origin]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


def _assert_field(spec, schema, key, wire):
    assert _wire_types(spec, _at(spec, schema, key)) == set(wire.split("|")), key


@pytest.fixture(scope="module")
def named_scope_contract_inputs():
    from main import app

    calls, unresolved = _frontend_calls()
    fields, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, fields, children


@pytest.mark.parametrize("case", CASES, ids=("members", "member-candidates", "private-attachments", "bound-attachments"))
def test_member_attachment_consumer_actual_parser_and_wire_fields(case, named_scope_contract_inputs):
    site, route, root_type, consumed, expected_reads, correct, wrong, wrong_key = case
    spec, calls, unresolved, fields, children = named_scope_contract_inputs
    call, = [row for row in calls if row[5] == site]
    rel, line, func, method, endpoint, _ = call
    assert (method, endpoint) == ("GET", route)
    actual = {row[2] for row in _read_keys_for_call(*call[:5])}
    # Keep the precise unresolved boundary as an observable fact. If it goes
    # away naturally, re-review/remove the manual entry, not the parser guard.
    assert actual == expected_reads
    assert f"{site} -> GET {route}" in unresolved
    assert not {_read_key_mismatch(fields, children, ("GET", route), read)
                for read in actual if "<未解析" not in read} - {None}

    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(correct) == 1
    mutated = source.replace(correct, wrong, 1)
    wrong_reads = _source_read_keys(mutated, line, func, rel.endswith(".vue"))
    assert wrong_key in wrong_reads
    assert wrong_key in {_read_key_mismatch(fields, children, ("GET", route), read)
                         for read in wrong_reads if "<未解析" not in read}

    # Real declared API shapes, including cross-scope fields certified by the
    # actual component. Every field has a missing/type-change counterexample.
    schema = _response(spec, route)
    assert _wire_types(spec, schema) == {root_type}
    for key, wire in consumed.items():
        _assert_field(spec, schema, key, wire)
        for missing in (True, False):
            changed = deepcopy(spec)
            changed_schema = _response(changed, route)
            parts = key.split(".")
            parent = _at(changed, changed_schema, ".".join(parts[:-1])) if len(parts)>1 else changed_schema
            props = _resolve(changed, parent)["properties"]
            leaf = parts[-1]
            if missing:
                del props[leaf]
            else:
                props[leaf] = {"type": "object" if "boolean" in wire.split("|") else "boolean"}
            with pytest.raises(AssertionError):
                _assert_field(changed, changed_schema, key, wire)
