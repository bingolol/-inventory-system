"""Only stable named invoice call sites, with the existing actual AST and OpenAPI."""
from tests.unit.test_api_response_keys import (
    REPO_ROOT, _frontend_calls, _openapi_contract, _read_key_mismatch, _source_read_keys,
)

INVOICE_DETAIL = ("GET", "/api/invoices/{}")
INVOICE_LIST = ("GET", "/api/invoices")
RED = "frontend/src/components/invoices/RedInvoiceDialog.vue"
RETURN = "frontend/src/components/ReturnOrderDialog.vue"
PAGE = "frontend/src/views/Invoices.vue"


def test_invoice_named_sources_and_real_schema_detect_missing_keys():
    calls, unresolved = _frontend_calls()
    fields, children = _openapi_contract()
    detail = {"id", "invoice_no", "direction", "invoice_type", "issue_date", "counterparty_name",
              "certification_status", "notes", "pdf_path", "is_red_invoice", "can_edit",
              "amount_without_tax", "amount_with_tax", "tax_amount", "tax_rate", "red_pending_count",
              "red_applied_with_tax", "remaining_with_tax", "items", "booked_date", "review_status",
              "related_original_invoice_id", "related_order_type", "related_order_id", "change_type"}
    line_keys = {"id", "product_id", "product_name", "quantity", "unit_price", "tax_rate",
                 "total_price", "tax_amount", "amount_with_tax", "original_invoice_item_id",
                 "red_applied_quantity", "red_applied_with_tax", "remaining_quantity",
                 "remaining_without_tax", "remaining_tax", "remaining_with_tax"}
    assert detail <= fields[INVOICE_DETAIL]
    assert line_keys <= children[INVOICE_DETAIL]["items"]
    assert {"items", "total", "summary"} <= fields[INVOICE_LIST]
    assert {"id", "invoice_no", "is_red_invoice", "red_status", "counterparty_name",
            "amount_with_tax", "items"} <= children[INVOICE_LIST]["items"]
    sites = (
        (PAGE, "openEditDialog", "getInvoice", INVOICE_DETAIL, "readEditableInvoice(actual,row.id)",
         "readEditableInvoice(actual.qa_missing_invoice_fact,row.id)"),
        (PAGE, "openOriginal", "getInvoice", INVOICE_DETAIL, "readOriginalInvoice(actual,invoiceId)",
         "readOriginalInvoice(actual.qa_missing_invoice_fact,invoiceId)"),
        (RETURN, "readRed", "getInvoice", INVOICE_DETAIL, ".includes(red.review_status)",
         ".includes(red.qa_missing_invoice_fact)"),
        (RETURN, "readReturnOriginal", "getInvoice", INVOICE_DETAIL, "original.related_order_id!==orderId",
         "original.qa_missing_invoice_fact!==orderId"),
        (RED, "loadOptions", "getInvoices", INVOICE_LIST, "const items=await readAllPages(params=>invoicesApi.getInvoices(params,snapshot.api)",
         "const items=await readAllPages(params=>invoicesApi.getInvoices(params,snapshot.api).then(row=>row.qa_missing_invoice_fact)"),
        (RED, "loadOriginal", "getInvoice", INVOICE_DETAIL, "readBlueDetail(response,id)",
         "readBlueDetail(response.qa_missing_invoice_fact,id)"),
        (RED, "readRegistered", "getInvoice", INVOICE_DETAIL, "reviewKnown(actual.review_status)",
         "reviewKnown(actual.qa_missing_invoice_fact)"),
        (RED, "readRegisteredOriginal", "getInvoice", INVOICE_DETAIL,
         "readBlueDetail(response,actual.related_original_invoice_id)",
         "readBlueDetail(response.qa_missing_invoice_fact,actual.related_original_invoice_id)"),
    )
    for path, scope, method_name, endpoint, token, replacement in sites:
        site = f"{path}#{scope}#{method_name}"
        call, = [candidate for candidate in calls if candidate[5] == site]
        assert call[3:5] == endpoint
        assert f"{site} -> {endpoint[0]} {endpoint[1]}" in unresolved
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert source.count(token) == 1
        keys = _source_read_keys(source.replace(token, replacement, 1), call[1], method_name, True)
        assert "qa_missing_invoice_fact" in keys
        assert _read_key_mismatch(fields, children, endpoint, "qa_missing_invoice_fact") == "qa_missing_invoice_fact"
    assert not any(call[5] == f"{RED}#readRegistered#getInvoice#2" for call in calls)
    assert not any(call[5] == f"{RETURN}#readRed#getInvoice#2" for call in calls)
