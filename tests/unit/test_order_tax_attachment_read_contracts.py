"""Exact manual-review evidence for six genuinely proved unresolved sites.

The old scanner still owns identity, unresolved equality and mismatch checks.
Here each real backend contract is paired with the actual source binding, an
invalid concrete field substituted at that same binding, and separate real HTTP
and consumer-behavior tests. Unknown or ordinal sites are not registered.
"""
import pytest

from tests.unit import test_api_response_keys as api


# A mutation is local to the actual identified response, never a synthetic
# replacement endpoint; the existing parser and comparator must expose it.
CASES = [
    ("frontend/src/components/ReturnOrderDialog.vue#getOrder#getPurchase",
     ("GET", "/api/purchases/{}"), {"id", "items"},
     "row?.id!==id", "row?.not_a_contract_order_id!==id", "not_a_contract_order_id"),
    ("frontend/src/components/ReturnOrderDialog.vue#getOrder#getSale",
     ("GET", "/api/sales/{}"), {"id", "items"},
     "row?.id!==id", "row?.not_a_contract_order_id!==id", "not_a_contract_order_id"),
    ("frontend/src/composables/useTaxVersionScope.js#versions#getDeclarationVersions",
     ("GET", "/api/tax/declaration-versions"), {"id", "period", "account_id", "is_current"},
     "row.period!==period", "row.not_a_contract_tax_period!==period", "not_a_contract_tax_period"),
    ("frontend/src/stores/enums.js#fetchEnums#getEnums",
     ("GET", "/api/enums"), set(),
     "decodeEnumsEnvelope(data)", "decodeEnumsEnvelope(data.not_a_contract_envelope)", "not_a_contract_envelope"),
    ("frontend/src/utils/draftAttachment.js#bindDraftAfterSave#bindImage",
     ("POST", "/api/attachments/images/{}/bind"), {"id"},
     "result.id===draft.id", "result.not_a_contract_attachment_id===draft.id", "not_a_contract_attachment_id"),
    ("frontend/src/utils/draftAttachment.js#bindDraftAfterSave#listImages",
     ("GET", "/api/attachments/images"), {"items", "items.id"},
     "Array.isArray(current.items)", "Array.isArray(current.not_a_contract_items)", "not_a_contract_items"),
]


@pytest.mark.parametrize("site,endpoint,expected,old,mutation,bad", CASES,
                         ids=["purchase", "sale", "tax-versions", "enums", "image-bind", "image-list"])
def test_order_tax_attachment_real_binding_and_wrong_field_is_detected(site, endpoint, expected, old, mutation, bad):
    calls, unresolved = api._frontend_calls()
    call, = [item for item in calls if item[5] == site]
    rel, line, func, method, route, _ = call
    assert (method, route) == endpoint
    exact = f"{site} -> {method} {route}"
    # The reason for manual review is still present; resolving the parser
    # path later must remove the old registration, not silently retain it.
    assert exact in unresolved
    assert exact in api.KNOWN_UNRESOLVED_CALLS
    fields, children, _unresolved_endpoints, _routes = api._backend_contract()
    reads = api._actual_reads(site)
    assert expected <= reads
    assert fields[endpoint]  # do not register an empty/unprovable backend contract
    known = {read for read in reads if "<未解析" not in read}
    assert not {mismatch for read in known if (mismatch := api._read_key_mismatch(fields, children, endpoint, read))}
    source = (api.REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count(old) == 1
    mutant = source.replace(old, mutation, 1)
    wrong = api._source_read_keys(mutant, line, func, rel.endswith(".vue"))
    assert bad in {key.split(".")[0] for key in wrong}, wrong
    assert bad in {api._read_key_mismatch(fields, children, endpoint, key)
                   for key in wrong if "<未解析" not in key}


def test_order_tax_attachment_forwarded_consumer_contract_fields():
    """Deep fields used after the local binding have actual declared counterparts.

    This complements the local-call mutation test, not a claim the scanner
    follows arbitrary cross-function or component data flow. Consumer behavior
    is tested separately with malformed instances of these real field shapes.
    """
    fields, children, _unresolved_endpoints, _routes = api._backend_contract()
    purchase = ("GET", "/api/purchases/{}")
    sale = ("GET", "/api/sales/{}")
    for endpoint, partner in ((purchase, "supplier_name"), (sale, "customer_name")):
        assert {"id", "order_no", "business_date", "status", partner, "items"} <= fields[endpoint]
        assert {"id", "product_id", "product_name", "quantity"} <= children[endpoint]["items"]
        assert api._read_key_mismatch(fields, children, endpoint, "items.quantity") is None
        assert api._read_key_mismatch(fields, children, endpoint, "items.not_a_contract_quantity") == "items.not_a_contract_quantity"

    tax = ("GET", "/api/tax/declaration-versions")
    assert {"id", "account_id", "period", "is_current"} <= fields[tax]
    assert api._read_key_mismatch(fields, children, tax, "not_a_contract_tax_period") == "not_a_contract_tax_period"

    enums = ("GET", "/api/enums")
    assert fields[enums] == {"values", "labels"}
    assert api._read_key_mismatch(fields, children, enums, "not_a_contract_envelope") == "not_a_contract_envelope"

    bind = ("POST", "/api/attachments/images/{}/bind")
    listing = ("GET", "/api/attachments/images")
    descriptor = {"id", "image_url", "mime_type", "filename"}
    assert fields[bind] == descriptor
    assert fields[listing] == {"items", "legacy_pending"}
    assert children[listing]["items"] == descriptor
    assert api._read_key_mismatch(fields, children, listing, "items.not_a_contract_mime") == "items.not_a_contract_mime"
