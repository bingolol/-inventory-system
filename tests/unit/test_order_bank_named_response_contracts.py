"""Named consumer contracts: actual registered OpenAPI and real call sites.

The component tests keep the semantic/late-response negatives independent
of this scanner. Missing/renamed or mistyped actual schema fields must red.
"""
from copy import deepcopy

import pytest

from main import app
from tests.unit.test_api_response_keys import (
    REPO_ROOT, _backend_contract, _frontend_calls, _read_keys_for_call,
    _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response

ORDER = "frontend/src/components/OrderListView.vue"
QUICK = {"success": "boolean", "operation": "string", "entity_type": "string",
         "entity_id": "integer", "data.id": "integer", "data.invoice_no": "string",
         "data.direction": "string", "data.related_order_type": "null|string",
         "data.related_order_id": "integer|null", "data.is_red_invoice": "boolean"}
EDIT = {"id": "integer", "status": "string", "can_edit": "boolean",
        "customer_name": "null|string", "notes": "string", "customer_locked": "boolean",
        "line_lock_reason": "null|string", "requires_tax_rate": "boolean|null",
        "items": "array", "items.*.product_id": "integer", "items.*.product_name": "null|string",
        "items.*.quantity": "integer", "items.*.gross_unit_price": "null|string",
        "items.*.unit_price": "string"}


CASES = [
    (ORDER + "#_createSaleViaInvoice#quickCreateInvoice", ("POST", "/api/invoices/quick"),
     {**QUICK, "sale_order_id": "integer|null"}),
    (ORDER + "#_createPurchase#quickCreateInvoice", ("POST", "/api/invoices/quick"), QUICK),
    (ORDER + "#showEdit#getSaleForEdit", ("GET", "/api/sales/{}/edit"), EDIT),
]

@pytest.fixture(scope="module")
def actual_contract():
    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children


def verify_named_response_contract(actual_contract, site, endpoint, fields):
    spec, calls, unresolved, roots, children = actual_contract
    call, = [row for row in calls if row[5] == site]
    rel, line, fn, method, route, _ = call
    assert (method, route) == endpoint
    assert f"{site} -> {method} {route}" in unresolved
    reads = {row[2] for row in _read_keys_for_call(*call[:5])}
    assert not {_read_key_mismatch(roots, children, endpoint, key)
                for key in reads if "<未解析" not in key} - {None}
    for path, wire in fields.items():
        _field(spec, endpoint, path, wire)
        parts = path.split(".")
        missing = deepcopy(spec)
        parent, = _objects_at(missing, _response(missing, endpoint), parts[:-1])
        del parent["properties"][parts[-1]]
        with pytest.raises(AssertionError):
            _field(missing, endpoint, path, wire)
        wrong = deepcopy(spec)
        parent, = _objects_at(wrong, _response(wrong, endpoint), parts[:-1])
        parent["properties"][parts[-1]] = {"type": "object"}
        with pytest.raises(AssertionError):
            _field(wrong, endpoint, path, wire)
    return rel, line, fn, roots, children, reads


@pytest.mark.parametrize("site,endpoint,fields", CASES, ids=("sale-quick", "purchase-quick", "edit"))
def test_order_named_wire_and_schema_drift(actual_contract, site, endpoint, fields):
    rel, line, fn, roots, children, reads = verify_named_response_contract(actual_contract, site, endpoint, fields)
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    if fn == "quickCreateInvoice":
        # Both calls pass their locally scoped result, not another creation receipt.
        lines = source.splitlines(keepends=True)
        index = next(i for i in range(line - 1, len(lines)) if "readCreatedOrder(created,scope)" in lines[i])
        assert "readCreatedOrder(created,scope)" in lines[index]
        lines[index] = lines[index].replace("readCreatedOrder(created,scope)", "readCreatedOrder(created.invalid_receipt,scope)")
        changed = "".join(lines)
        bad = "invalid_receipt"
    else:
        assert fn == "getSaleForEdit"
        assert source.count("validSaleEdit(detail)") == 1
        changed = source.replace("validSaleEdit(detail)", "validSaleEdit(detail.invalid_edit_receipt)", 1)
        bad = "invalid_edit_receipt"
    assert changed != source
    mutated = _source_read_keys(changed, line, fn, rel.endswith(".vue"))
    assert bad in mutated
    assert _read_key_mismatch(roots, children, endpoint, bad) == bad


def test_invoice_validation_domains_are_published_from_the_backend_truth_source():
    from main import get_enums
    from enums import INVOICE_DIRECTION_VALUES, INVOICE_REVIEW_STATUS_VALUES
    values = get_enums()["values"]
    assert values["invoice_direction"] is INVOICE_DIRECTION_VALUES
    assert values["invoice_review_status"] is INVOICE_REVIEW_STATUS_VALUES


@pytest.mark.parametrize('name,path', [('getPurchase','/api/purchases/{}'), ('getSale','/api/sales/{}')])
def test_created_order_readback_uses_real_owned_order_fields(actual_contract, name, path):
    spec, calls, unresolved, roots, children = actual_contract
    site = ORDER + '#readCreatedOrder#' + name
    call, = [row for row in calls if row[5] == site]
    assert call[3:5] == ('GET', path)
    identity = f'{site} -> GET {path}'
    from tests.unit.test_api_response_keys import KNOWN_UNRESOLVED_CALLS, _api_functions_from_source
    assert identity in unresolved and identity in KNOWN_UNRESOLVED_CALLS
    api = (REPO_ROOT / 'frontend/src/api/orders.js').read_text(encoding='utf-8')
    assert _api_functions_from_source(api)[name] == ('GET', path)
    endpoint = ('GET', path)
    for field, wire in {'id':'integer','has_invoice':'boolean','source_type':'null|string',
                        'order_no':'null|string','status':'string'}.items():
        _field(spec, endpoint, field, wire)
        assert _read_key_mismatch({endpoint:roots[endpoint]-{field}}, children, endpoint, field)==field
    source = (REPO_ROOT / ORDER).read_text(encoding='utf-8')
    assert "actual?.id===id&&actual.has_invoice===true&&actual.source_type==='invoice'" in source
    assert 'ordersApi.getSale(id,scope.api):ordersApi.getPurchase(id,scope.api)' in source
