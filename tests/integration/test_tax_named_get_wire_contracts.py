"""Real authorized synthetic GET facts; never send a tax filing or payment."""
from decimal import Decimal

from enums import (INVOICE_DIRECTION_VALUES, INVOICE_TYPE_VALUES,
                   TAXPAYER_IDENTITY_CONFIRMATION_STATUS_VALUES, TAXPAYER_IDENTITY_CONFIRMATION_STATUS_PATTERN)
from schemas.account import TaxpayerIdentityHistoryOut

from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


def _accepted(client, book, path, **kwargs):
    response = _scoped(client, "GET", path, book, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def test_named_tax_gets_actual_scope_period_nullable_and_zero_facts(client, db):
    a = _new(client, "named-tax-get-a")
    b = _new(client, "named-tax-get-b")

    # Actual local historical evidence, not a filing, payment or journal write.
    for book, name, amount in ((a, "合成甲原始税务证据", None), (b, "合成乙原始税务证据", "0.00")):
        created = _scoped(client, "POST", "/api/historical-tax-evidence", book, json={
            "record_type": "payment", "tax_name": name, "payment_nature": "unknown", "amount": amount,
            "source_reference": "合成证据-" + name, "source_position": "第一行",
            "verification_status": "pending", "notes": "缺证保留待核",
        })
        assert created.status_code == 200, created.text

    enum_response = client.get("/api/enums")
    assert enum_response.status_code == 200
    domains = enum_response.json()["values"]
    assert domains["taxpayer_identity_confirmation_status"] == list(TAXPAYER_IDENTITY_CONFIRMATION_STATUS_VALUES)
    assert domains["invoice_direction"] == list(INVOICE_DIRECTION_VALUES)
    assert domains["invoice_type"] == list(INVOICE_TYPE_VALUES)
    assert TaxpayerIdentityHistoryOut.model_json_schema()["properties"]["confirmation_status"]["pattern"] == TAXPAYER_IDENTITY_CONFIRMATION_STATUS_PATTERN
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    seen_ids = {}
    for book, name, amount in ((a, "合成甲原始税务证据", None), (b, "合成乙原始税务证据", "0.00")):
        evidence = _accepted(client, book, "/api/historical-tax-evidence", params={"skip": 0, "limit": 50})
        assert evidence["total"] == 1
        row, = evidence["items"]
        assert row["account_id"] == book["id"] and row["tax_name"] == name
        assert row["amount"] == amount and row["payer_date"] is None and row["reported_date"] is None
        assert row["record_type"] == "payment" and row["verification_status"] == "pending"
        assert row["period_start"] is None and row["period_end"] is None and row["supersedes_id"] is None
        assert isinstance(row["source_reference"], str) and row["source_position"] == "第一行"

        history = _accepted(client, book, f"/api/accounts/{book['id']}/taxpayer-identities")
        original, = history
        assert original["taxpayer_type"] == "small_scale" and original["is_initial"] is True
        assert original["confirmation_status"] == "confirmed" and original["superseded_by_id"] is None
        assert original["confirmation_status"] in domains["taxpayer_identity_confirmation_status"]
        assert isinstance(original["id"], int) and original["id"] > 0
        assert original["effective_date"] and original["basis"]
        seen_ids[book["id"]] = original["id"]

        income = _accepted(client, book, "/api/income-tax-report", params={"year": 2026, "quarter": 2})
        assert (income["account_id"], income["year"], income["quarter"]) == (book["id"], 2026, 2)
        for key in ("total_revenue_l1", "total_cost", "operating_expenses", "gross_profit",
                    "taxable_income", "tax_amount", "reduction_amount"):
            assert isinstance(income[key], str) and Decimal(income[key]) == 0, (key, income)
        assert isinstance(income["small_micro_unconfirmed"], bool)

        check = _accepted(client, book, "/api/tax/check", params={"period": "2026-05", "sales": "0"})
        assert check["period"] == "2026-05" and check["declared_source"] == "manual"
        assert type(check["all_passed"]) is bool
        detail = next(item for item in check["checks"] if item["key"] == "sales")
        assert detail["book_exact"] == detail["declared_exact"] == "0.00"
        assert detail["passed"] is True and detail["status"] == "ok"
        assert check["segments"] and all(isinstance(segment["checks"], list) for segment in check["segments"])
        assert isinstance(check["warnings"], list)

    assert seen_ids[a["id"]] != seen_ids[b["id"]]
    # Same selected numeric account paired with the wrong permanent UID must
    # not read any data. The old identity-list wire has no row account_id, so
    # this is proved at the real selected authorization/HTTP boundary.
    wrong = {**a, "ledger_uid": b["ledger_uid"]}
    for path, params in (
        (f"/api/accounts/{a['id']}/taxpayer-identities", {}),
        ("/api/historical-tax-evidence", {}),
        ("/api/income-tax-report", {"year": 2026, "quarter": 2}),
        ("/api/tax/check", {"period": "2026-05"}),
    ):
        denied = _scoped(client, "GET", path, wrong, params=params)
        assert denied.status_code == 409, (path, denied.text)
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
