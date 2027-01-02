"""Actual named tax readers; no parser waiver or blanket response assumption."""
from copy import deepcopy

import pytest

from tests.unit.test_api_response_keys import (
    REPO_ROOT, _backend_contract, _frontend_calls, _read_keys_for_call,
    _read_key_mismatch, _source_read_keys,
)
from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response


IDENTITY = {f"*.{key}": wire for key, wire in {
    "id": "integer", "taxpayer_type": "string", "effective_period": "string",
    "effective_date": "null|string", "basis": "string", "confirmation_status": "string",
    "confirmed_at": "null|string", "superseded_by_id": "integer|null", "is_initial": "boolean",
}.items()}
HISTORICAL = {"total": "integer", "items": "array", **{f"items.*.{key}": wire for key, wire in {
    "id": "integer", "account_id": "integer", "record_type": "string", "tax_name": "string",
    "payment_nature": "string", "period_start": "null|string", "period_end": "null|string",
    "amount": "null|string", "reported_date": "null|string", "payer_date": "null|string",
    "payer_name": "null|string", "payer_basis": "string", "source_reference": "string",
    "source_position": "string", "verification_status": "string", "notes": "string",
    "supersedes_id": "integer|null",
}.items()}}
INCOME = {
    "year": "integer", "quarter": "integer|null", "account_id": "integer",
    "total_revenue_l1": "string", "total_cost": "string", "operating_expenses": "string",
    "gross_profit": "string", "taxable_income": "string", "tax_rate": "string", "tax_amount": "string",
    "reduction_amount": "string", "reduction_item": "string",
    "small_micro_unconfirmed": "boolean", "small_micro_missing": "string",
}
CHECK_ITEM = {
    "key": "string", "name": "string", "period_start": "string", "period_end": "string", "taxpayer_type": "string",
    "book_exact": "null|string", "declared_exact": "null|string", "diff_exact": "null|string",
    "passed": "boolean", "status": "string", "reason": "string", "basis": "string",
}
CHECK_LINE = {"direction": "string", "invoice_no": "null|string", "issue_date": "string", "invoice_type": "string",
              "taxpayer_type": "string", "amount_without_tax_exact": "string", "tax_amount_exact": "string"}
CHECK = {"period": "string", "period_start": "string", "period_end": "string", "all_passed": "boolean",
         "checks": "array", "invoice_lines": "array", "segments": "array", "warnings": "array",
         **{f"checks.*.{key}": wire for key, wire in CHECK_ITEM.items()},
         **{f"invoice_lines.*.{key}": wire for key, wire in CHECK_LINE.items()},
         **{f"segments.*.{key}": "string" for key in ("period", "taxpayer_type", "invoice_period_start",
                                                    "invoice_period_end", "book_period_start", "book_period_end")},
         "segments.*.checks": "array", "segments.*.invoice_lines": "array",
         **{f"segments.*.checks.*.{key}": wire for key, wire in CHECK_ITEM.items()},
         **{f"segments.*.invoice_lines.*.{key}": wire for key, wire in CHECK_LINE.items()}}

CASES = (
    ("frontend/src/components/TaxpayerIdentityHistory.vue#refresh#getTaxpayerIdentities",
     ("GET", "/api/accounts/{}/taxpayer-identities"), IDENTITY,
     "readTaxpayerIdentityRows(actual,enumsStore.enums)", "readTaxpayerIdentityRows(actual.invalid_identity_rows,enumsStore.enums)", "invalid_identity_rows"),
    ("frontend/src/views/HistoricalTaxEvidence.vue#load#getHistoricalTaxEvidence",
     ("GET", "/api/historical-tax-evidence"), HISTORICAL,
     "readHistoricalTaxEvidencePage(result,scope.api._boundAccountId,skip,limit)",
     "readHistoricalTaxEvidencePage(result.invalid_evidence_page,scope.api._boundAccountId,skip,limit)", "invalid_evidence_page"),
    ("frontend/src/components/IncomeTaxReportSection.vue#request#getIncomeTaxReport",
     ("GET", "/api/income-tax-report"), INCOME,
     "return await invoicesApi.getIncomeTaxReport(queryYear,queryQuarter,scope)",
     "const received=await invoicesApi.getIncomeTaxReport(queryYear,queryQuarter,scope);return received.invalid_income_estimate",
     "invalid_income_estimate"),
    ("frontend/src/views/TaxReport.vue#handleTaxCheck#taxCheck",
     ("GET", "/api/tax/check"), CHECK,
     "readTaxCheckResult(r,params.period,enumsStore.enums)", "readTaxCheckResult(r.invalid_tax_result,params.period,enumsStore.enums)", "invalid_tax_result"),
)


@pytest.fixture(scope="module")
def actual_inputs():
    from main import app

    calls, unresolved = _frontend_calls()
    roots, children, _, _ = _backend_contract()
    return app.openapi(), calls, unresolved, roots, children


@pytest.mark.parametrize("site,endpoint,consumed,old,mutation,bad", CASES,
                         ids=("identity", "historical-evidence", "income-estimate", "tax-check"))
def test_named_tax_get_actual_schema_and_same_site_mutations(actual_inputs, site, endpoint, consumed, old, mutation, bad):
    spec, calls, unresolved, roots, children = actual_inputs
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
    for path, wire in consumed.items():
        _field(spec, endpoint, path, wire)
        parts = path.split(".")
        for missing in (True, False):
            changed = deepcopy(spec)
            parent, = _objects_at(changed, _response(changed, endpoint), parts[:-1])
            props = parent["properties"]
            if missing:
                del props[parts[-1]]
            else:
                props[parts[-1]] = {"type": "object"}
            with pytest.raises(AssertionError):
                _field(changed, endpoint, path, wire)


def test_identity_history_preserves_existing_public_wire_without_fabricated_account_id(actual_inputs):
    spec, *_ = actual_inputs
    endpoint = ("GET", "/api/accounts/{}/taxpayer-identities")
    row, = _objects_at(spec, _response(spec, endpoint), ["*"])
    assert set(row["properties"]) == {path.removeprefix("*.") for path in IDENTITY}
    assert set(row["required"]) == set(row["properties"])
    assert row["additionalProperties"] is False
    assert "account_id" not in row["properties"]
