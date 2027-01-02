"""Real readAllPages decoder provenance; all opaque downstream reads stay unknown."""
from pathlib import Path

import pytest

from tests.unit.test_api_response_keys import (
    _actual_reads, _backend_contract, _frontend_calls,
    _invoke_read_ast, _read_key_mismatch,
)


SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"
RED = "frontend/src/components/invoices/RedInvoiceDialog.vue"
INTAKE = "frontend/src/components/IntakeBusiness.vue"
CALLER = SRC / "components" / "invoices" / "RedInvoiceDialog.vue"
DECODER = SRC / "composables" / "readResource.js"
HELPER = SRC / "composables" / "readAllPages.js"
CALL_EXPRESSION = "const existing=await readAllPages(params=>invoicesApi.getInvoices(params,snapshot.api)"
ROW_FIELDS = {"items", "total", "items.id"}
RESOLVED = ROW_FIELDS | {
    "items.invoice_no", "items.is_red_invoice", "items.related_original_invoice_id",
}


@pytest.mark.parametrize("site,endpoint,expected,opaque", [
    (RED + "#save#getInvoices", ("GET", "/api/invoices"), RESOLVED, False),
    (RED + "#loadOptions#getInvoices", ("GET", "/api/invoices"), ROW_FIELDS, True),
    (INTAKE + "#load#getCustomers", ("GET", "/api/customers"), ROW_FIELDS, True),
    (INTAKE + "#load#getSuppliers", ("GET", "/api/suppliers"), ROW_FIELDS, True),
    (INTAKE + "#load#getProducts", ("GET", "/api/products"), ROW_FIELDS, True),
], ids=("invoice-local", "invoice-opaque", "customers", "suppliers", "products"))
def test_real_read_all_pages_keeps_opaque_consumers_unknown(site, endpoint, expected, opaque):
    calls, unresolved = _frontend_calls()
    fields, children, _, _ = _backend_contract()
    original, = [call for call in calls if call[5] == site]
    assert original[3:5] == endpoint
    keys = _actual_reads(site)
    assert expected <= keys
    unknown = {key for key in keys if "<未解析" in key}
    assert bool(unknown) is opaque
    assert (f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved) is opaque
    assert not {bad for key in keys - unknown
                if (bad := _read_key_mismatch(fields, children, endpoint, key))}, (site, endpoint)


def _mutate_actual_source(file, old, new):
    sources = []
    for target in (DECODER, HELPER, CALLER):
        text = target.read_text(encoding="utf-8")
        if target == file:
            assert old in text
            text = text.replace(old, new, 1)
        sources.append({"path": str(target), "source": text})
    code = sources[-1]["source"]
    # Identify the mutation's real source occurrence, not a pinned line number.
    start = code.index("const existing=await readAllPages")
    offset = code.index("getInvoices", start)
    line = code.count("\n", 0, offset) + 1
    result = _invoke_read_ast(sources)
    return set(result[str(CALLER)].get(f"{line}:getInvoices", ()))


def test_wrong_real_decoded_item_field_is_compared_to_backend_schema():
    keys = _mutate_actual_source(
        CALLER, "const matches=existing.filter(row=>String(row.invoice_no)",
        "const matches=existing.filter(row=>String(row.nonexistent_invoice_field)",
    )
    assert "items.nonexistent_invoice_field" in keys
    fields, children, _, _ = _backend_contract()
    assert _read_key_mismatch(fields, children, ("GET", "/api/invoices"),
                              "items.nonexistent_invoice_field") == "items.nonexistent_invoice_field"


@pytest.mark.parametrize("file,old,new,retained", [
    (DECODER, "itemsKey = 'items', totalKey = 'total'",
     "itemsKey = 'not_actual_items', totalKey = 'total'", set()),
    (HELPER, "if (item.id == null", "if (item.different_id == null", set()),
    (CALLER, CALL_EXPRESSION, "const readAllPages = unknownLoader; " + CALL_EXPRESSION, set()),
    (CALLER, CALL_EXPRESSION, "const invoicesApi = arbitraryClient; " + CALL_EXPRESSION, set()),
    (CALLER, "const matches=existing.filter", "sendElsewhere(existing); const matches=existing.filter", ROW_FIELDS),
    (CALLER, CALL_EXPRESSION,
     "const existing=await readAllPages(params=>wrap(invoicesApi.getInvoices(params,snapshot.api))", set()),
    (CALLER, "String(row.invoice_no)===String(payload.invoice_no)",
     "String(row[unknownKey])===String(payload.invoice_no)", ROW_FIELDS),
])
def test_changed_decoder_shadowed_source_or_opaque_read_cannot_be_proved(file, old, new, retained):
    keys = _mutate_actual_source(file, old, new)
    assert retained <= keys
    # A GET without proven reads is unresolved by the original caller scanner;
    # a partially proved raw escape also retains its explicit unknown marker.
    assert not keys or any("<未解析" in key for key in keys)
