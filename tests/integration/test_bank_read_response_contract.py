"""Real bank-list selections and original statement facts in two synthetic ledgers.

The statement route currently returns a dynamic dictionary. This actual
sample is evidence for a future explicit typed contract, not a gate waiver.
"""
from decimal import Decimal

from tests.integration.test_ledger_identity import _new, _physical_snapshot, _scoped


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_group4_bank_list_and_exact_original_statement_read_without_writes(client, db):
    a = _new(client, "合成银行列表甲账")
    b = _new(client, "合成银行列表乙账")
    banks = {}
    for book, suffix, code in ((a, "甲", "A"), (b, "乙", "B")):
        expected = {"bank_name": f"合成银行{suffix}", "account_number": f"SYN-{code}-0001",
                    "description": f"合成独立备注{suffix}"}
        row = _ok(_scoped(client, "POST", "/api/bank-accounts", book, json={**expected, "balance": 0}))
        banks[book["id"]] = (row["id"], expected)
    aid, expected_a = banks[a["id"]]
    statement = _ok(_scoped(client, "POST", "/api/bank/statement", a, json={
        "bank_account_id": aid, "period_start": "2026-03-01", "period_end": "2026-03-31",
        "opening_balance": None, "closing_balance": "7.00", "basis_source_type": "system_query",
        "basis_source_detail": "合成银行原件仅记期末余额（非真实客户）", "basis_confirmed": True,
        "lines": [{"transaction_date": "2026-03-10", "amount": "7.00", "description": "合成银行利息"}],
    }))
    path = f"/api/bank/statement/{statement['id']}"
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    for book in (a, b):
        identifier, expected = banks[book["id"]]
        response = _ok(_scoped(client, "GET", "/api/bank-accounts", book))
        assert response["total"] == 1
        row, = response["items"]
        assert row["id"] == identifier and row["account_id"] == book["id"]
        assert {key: row[key] for key in expected} == expected
        assert isinstance(row["balance"], str) and Decimal(row["balance"]) == 0
    assert banks[a["id"]][0] != banks[b["id"]][0]
    assert expected_a["bank_name"] != banks[b["id"]][1]["bank_name"]
    original = _ok(_scoped(client, "GET", path, a))
    assert original["id"] == statement["id"] and original["bank_account_id"] == aid
    assert original["period_start"] == "2026-03-01" and original["period_end"] == "2026-03-31"
    assert original["opening_balance"] is None and Decimal(str(original["closing_balance"])) == 7
    assert original["basis_confirmed"] is True and original["basis_source_type"] == "system_query"
    assert original["basis_source_detail"] == "合成银行原件仅记期末余额（非真实客户）"
    line, = original["lines"]
    assert line["transaction_date"] == "2026-03-10" and Decimal(str(line["amount"])) == 7
    # No direct record/foreign bank ID can bypass permanent ledger authority.
    denied = _scoped(client, "GET", path, b)
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "ORDER_NOT_FOUND", denied.text
    assert "合成银行原件" not in denied.text and "opening_balance" not in denied.json()
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
