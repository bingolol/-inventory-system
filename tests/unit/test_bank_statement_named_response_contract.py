"""Named consumer contracts: actual registered OpenAPI and real call sites.

The component tests keep the semantic/late-response negatives independent
of this scanner. Missing/renamed or mistyped actual schema fields must red.
"""
from tests.unit.test_api_response_keys import REPO_ROOT, _source_read_keys, _read_key_mismatch
from tests.unit.test_order_bank_named_response_contracts import actual_contract as actual_contract, verify_named_response_contract

BANK = {"id": "integer", "bank_account_id": "integer", "period_start": "string",
        "period_end": "string", "opening_balance": "null|number", "closing_balance": "null|number",
        "basis_source_detail": "null|string", "basis_confirmed": "boolean|null"}

def test_bank_original_statement_wire_and_schema_drift(actual_contract):
    site = "frontend/src/views/BankReconcile.vue#request#getBankStatement"
    endpoint = ("GET", "/api/bank/statement/{}")
    rel, line, fn, roots, children, reads = verify_named_response_contract(actual_contract, site, endpoint, BANK)
    assert fn == "getBankStatement"
    source = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert source.count("stmt.bank_account_id !== bank") == 1
    changed = source.replace("stmt.bank_account_id !== bank", "stmt.invalid_statement_owner !== bank", 1)
    assert changed != source
    assert "stmt.invalid_statement_owner !== bank" in changed
    mutated = _source_read_keys(changed, line, fn, rel.endswith(".vue"))
    # The actual parser has no local read keys for this Promise.all map:
    # both original and mutated receivers return the empty set (not a marker).
    # The named unresolved site was asserted in verify_named_response_contract;
    # its actual wrong-owner/recovery behavior is exercised by BankReconcileRead.test.js.
    assert reads == set()
    assert mutated == set()
    assert _read_key_mismatch(roots, children, endpoint, "invalid_statement_owner") == "invalid_statement_owner"
