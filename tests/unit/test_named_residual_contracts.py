"""Exact, separately owned intake, tax-check and cash receipt boundaries."""
from schemas.intake_business import BusinessOut
from schemas.tax_check import TaxCheckResponse
from schemas.receipt import ReceiptOut
from tests.unit.test_api_response_keys import (
    KNOWN_UNRESOLVED_CALLS, REPO_ROOT, _api_functions_from_source, _frontend_calls,
)


def test_named_read_and_write_consumers_have_the_expected_real_owner_fields():
    cases = (
        ('components/IntakeBusiness.vue#readIntakeBusiness#getBusiness', 'intake', 'getBusiness',
         'GET', '/api/intakes/{}/business', BusinessOut,
         {'intake_id', 'revision', 'facts', 'history', 'status', 'missing_fields', 'field_labels'}),
        ('views/TaxReport.vue#showTaxCheckDialog#taxCheck', 'invoices', 'taxCheck',
         'GET', '/api/tax/check', TaxCheckResponse,
         {'period', 'period_start', 'period_end', 'checks', 'invoice_lines', 'segments', 'all_passed', 'warnings'}),
        ('views/FundTransactions.vue#createFundRecord#createReceipt', 'receipts', 'createReceipt',
         'POST', '/api/receipts', ReceiptOut,
         {'id', 'account_id', 'receipt_type', 'related_entity_type', 'related_entity_id', 'receipt_method',
          'bank_account_id', 'receipt_date', 'amount', 'idempotency_key'}),
    )
    calls, unresolved = _frontend_calls()
    for suffix, module, name, method, path, model, fields in cases:
        site = 'frontend/src/' + suffix
        row, = [x for x in calls if x[5] == site]
        assert row[3:5] == (method, path)
        identity = f'{site} -> {method} {path}'
        assert identity in unresolved and identity in KNOWN_UNRESOLVED_CALLS
        source = (REPO_ROOT / f'frontend/src/api/{module}.js').read_text(encoding='utf-8')
        assert _api_functions_from_source(source)[name] == (method, path)
        assert fields <= (set(model.model_fields) | set(model.model_computed_fields))
        for key in fields:
            assert not fields <= ((set(model.model_fields) | set(model.model_computed_fields)) - {key})


def test_receipt_write_wire_is_typed_and_checks_every_displayed_original_field():
    from main import app
    from copy import deepcopy
    import pytest
    from tests.unit.test_fixed_asset_mcp_named_read_contracts import _field, _objects_at, _response
    spec=app.openapi()
    endpoint=('POST','/api/receipts')
    for path,wire in {'id':'integer','account_id':'integer','receipt_type':'string',
            'related_entity_type':'string','related_entity_id':'integer','receipt_method':'string',
            'bank_account_id':'integer|null','receipt_date':'string','amount':'number',
            'idempotency_key':'string'}.items():
        key='data.'+path
        _field(spec,endpoint,key,wire)
        broken=deepcopy(spec)
        parent,=_objects_at(broken,_response(broken,endpoint),['data'])
        del parent['properties'][path]
        with pytest.raises(AssertionError):_field(broken,endpoint,key,wire)
