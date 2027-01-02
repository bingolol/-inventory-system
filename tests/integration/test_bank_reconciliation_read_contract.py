"""The model emits exactly the actual legacy and current GET payloads."""
from copy import deepcopy
from decimal import Decimal
import json

import fastapi.routing
import pytest
from pydantic import TypeAdapter, ValidationError

from factories import api_create_bank_account
from helpers import make_headers
from models_bank import BankReconciliation
from schemas.bank_reconciliation import BankReconciliationReadOut
from tests.integration.test_bank_source_convergence import _ok
from tests.integration.test_ledger_identity import _new, _scoped


URL = "/api/bank/reconciliation"


def _capture_response_before_serialization(monkeypatch):
    original = fastapi.routing.serialize_response
    seen = []

    async def capture(**kwargs):
        value = kwargs["response_content"]
        if isinstance(value, dict) and "book_balance_scope" in value and "requires_bank_account" in value:
            seen.append(deepcopy(value))
        return await original(**kwargs)

    monkeypatch.setattr(fastapi.routing, "serialize_response", capture)
    return seen


def _same_json(a, b):
    # A response model may order keys differently. Neither key presence,
    # null, numeric representation nor any nested JSON value may change.
    dump = lambda v: json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert dump(a) == dump(b)


def _read(client, headers, params, seen):
    count = len(seen)
    response = client.get(URL, headers=headers, params=params)
    assert response.status_code == 200, response.text
    assert len(seen) == count + 1
    _same_json(response.json(), seen[-1])
    return response.json()


def test_bank_read_exact_modern_branches_history_and_cross_scope(client, db, fresh_tables, monkeypatch):
    seen = _capture_response_before_serialization(monkeypatch)
    h = make_headers(account_id=1)
    period = {"period": "2026-03"}
    empty = _read(client, h, period, seen)
    assert empty["exists"] is False and empty["requires_bank_account"] is True
    assert empty["bank_account_id"] is None and empty["statement_ids"] == []
    assert empty["book_balance"] is None and "selected_candidate_id" not in empty
    bank, _ = api_create_bank_account(client, h, name="合成模型银行")
    scope = {**period, "bank_account_id": bank}
    unimported = _read(client, h, scope, seen)
    assert unimported["exists"] is False and unimported["statement_imported"] is False
    assert unimported["selected_candidate_id"] is None and unimported["reason_code"] == "statement_source_required"

    statement = _ok(client, "/api/bank/statement", {
        "bank_account_id": bank, "period_start": "2026-03-01", "period_end": "2026-03-31",
        "opening_balance": "0.00", "closing_balance": "7.00", "basis_source_type": "system_query",
        "basis_source_detail": "合成银行真实结息原件", "basis_confirmed": True,
        "lines": [{"transaction_date": "2026-03-10", "amount": "7.00", "description": "银行利息结息"}],
    })
    scope = {**scope, "statement_id": statement["id"]}
    candidate = _read(client, h, scope, seen)
    assert candidate["exists"] is False and candidate["statement_imported"] is True
    assert candidate["statement_ids"] == [statement["id"]] and candidate["can_reconcile"] is True
    assert candidate["statement_candidates"][0]["closing_balance"] == "7.00"
    rec = _ok(client, "/api/bank/reconcile", params=scope)
    current = _read(client, h, scope, seen)
    assert current["id"] == rec["id"] and current["exists"] is True
    assert current["book_balance_scope"] == "bank_account"
    item, = current["items"]
    assert item["can_confirm_fee"] is True and item["fee_suggestion"] == "interest_income"
    assert item["fee_kind"] is None and Decimal(str(item["amount"])) == 7
    # Record actual later bank interest, changing the old input evidence.
    _ok(client, "/api/bank/entry", {"entry_type": "interest_income", "amount": "7",
        "transaction_date": "2026-03-10", "bank_account_id": bank})
    stale = _read(client, h, scope, seen)
    assert stale["reason_code"] == "bank_book_source_changed" and stale["can_revise"] is True
    assert stale["book_balance"] is None and stale["legacy_pending"] is True
    new = _ok(client, f"/api/bank/reconciliation/{rec['id']}/revise",
              {"reason": "核实合成原件后实际结息已经登记"})
    history = _read(client, h, scope, seen)
    assert history["id"] == new["id"] and history["items"] == []
    historical, = history["history"]
    assert historical["id"] == rec["id"] and historical["superseded_by_id"] == new["id"]
    assert historical["items"][0]["id"] == item["id"] and historical["archived_matches"]
    assert history["book_balance"] == 7 and history["balanced"] is True

    other = _new(client, "typed-bank-cross-scope")
    before = len(seen)
    denied = _scoped(client, "GET", URL, other, params=scope)
    assert denied.status_code in (404, 422), denied.text
    assert denied.json()["error"]["code"] == "BANK_ACCOUNT_NOT_FOUND"
    assert len(seen) == before
    other_empty = _scoped(client, "GET", URL, other, params=period)
    assert other_empty.status_code == 200
    _same_json(other_empty.json(), seen[-1])
    assert other_empty.json()["bank_account_id"] is None


def test_bank_read_exact_legacy_unknown_and_conflict(client, db, fresh_tables, monkeypatch):
    seen = _capture_response_before_serialization(monkeypatch)
    h = make_headers(account_id=1)
    bank, _ = api_create_bank_account(client, h, name="合成旧对账来源")
    # Construct isolated historical rows with unresolved original references.
    # No actual bank transaction, statement, amount or evidence is invented.
    rows = [
        BankReconciliation(account_id=1, bank_account_id=bank, period="2026-03", status="confirmed"),
        BankReconciliation(account_id=1, bank_account_id=bank, period="2026-04", status="draft"),
        BankReconciliation(account_id=1, bank_account_id=bank, period="2026-04", status="draft"),
    ]
    db.add_all(rows)
    db.flush()
    ids = [r.id for r in rows]
    db.commit()
    legacy = _read(client, h, {"period": "2026-03", "bank_account_id": bank}, seen)
    assert legacy["reason_code"] == "legacy_statement_unknown" and legacy["id"] == ids[0]
    assert legacy["status"] == "pending_review" and legacy["legacy_status"] == "confirmed"
    assert legacy["statement_id"] is None and "selected_candidate_id" not in legacy
    conflict = _read(client, h, {"period": "2026-04", "bank_account_id": bank}, seen)
    assert conflict["reason_code"] == "reconciliation_history_conflict"
    assert conflict["reconciliation_ids"] == ids[1:] and "id" not in conflict
    assert conflict["book_balance"] is None and not conflict["can_reconcile"]


def test_bank_read_schema_fails_unknown_or_missing_fields(client, db, fresh_tables, monkeypatch):
    seen = _capture_response_before_serialization(monkeypatch)
    empty = _read(client, make_headers(account_id=1), {"period": "2026-03"}, seen)
    adapter = TypeAdapter(BankReconciliationReadOut)
    _same_json(adapter.dump_python(adapter.validate_python(empty), mode="json"), empty)
    for corrupt in ({**empty, "unknown": "not a documented response"},
                    {k: v for k, v in empty.items() if k != "statement_ids"},
                    {**empty, "id": 123}):
        with pytest.raises(ValidationError):
            adapter.validate_python(corrupt)
    schema = client.get("/openapi.json").json()
    result = schema["paths"][URL]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert len(result["anyOf"]) == 5
    for ref in result["anyOf"]:
        body = schema["components"]["schemas"][ref["$ref"].rsplit("/", 1)[-1]]
        assert {"bank_account_id", "statement_imported", "statement_ids", "book_balance_scope"} <= set(body["required"])
        assert body["additionalProperties"] is False
