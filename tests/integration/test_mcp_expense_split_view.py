"""一笔多费用，助手必须能核对分摊；付款金额不另算在主单上。"""
from decimal import Decimal
from helpers import get_account_id
from tests.integration.test_cash_entry_parity import (
    HEADERS, _create_expense, _payment_payload, _seed_bank, _set_account,
    authenticated_cash_mcp,  # noqa: F401
)
from tests.integration.test_mcp_ai_payment_funding import _invoke, _snapshot
from mcp_server import tools


def _parts(row):
    return sorted((part["expense_id"], Decimal(str(part["amount"]))) for part in row["expense_allocations"])


def test_expense_payment_allocation_visible_before_after_and_on_replay(client, db, authenticated_cash_mcp):
    bank = _seed_bank(client)
    first = _create_expense(client, "300.00")
    second = _create_expense(client, "140.00")
    _set_account()
    amounts = [{"expense_id": second, "amount": "140.00"}, {"expense_id": first, "amount": "100.01"}]
    args = _payment_payload(first, bank_account_id=bank, amount="240.01", expense_allocations=amounts,
                            idempotency_key="mcp-expenses-24001")
    expected = [(first, Decimal("100.01")), (second, Decimal("140"))]
    before = _snapshot(db, bank)
    assert _parts(_invoke(**args, dry_run=True)) == expected
    assert _snapshot(db, bank) == before
    payment = _invoke(**args)
    assert _parts(payment["result"]["data"]) == expected
    pid = payment["result"]["entity_id"]
    frozen = _snapshot(db, bank)
    [record] = tools.list_payments({"payment_type": "expense", "limit": 1})["payments"]
    assert record["id"] == pid and _parts(record) == expected
    web = client.get(f"/api/payments/{pid}", headers=HEADERS).json()
    assert web["account_id"] == get_account_id() and _parts(web) == expected
    assert _parts(_invoke(**args, dry_run=True)) == expected
    assert _invoke(**args)["result"]["_idempotent"]
    assert _snapshot(db, bank) == frozen


def test_single_payment_and_simple_lists_have_no_synthetic_allocations(client, db, authenticated_cash_mcp):
    bank = _seed_bank(client)
    first = _create_expense(client, "60.00")
    _set_account()
    assert tools.list_payments({})["payments"] == []
    args = _payment_payload(first, bank_account_id=bank, amount="40.00")
    assert "expense_allocations" not in _invoke(**args, dry_run=True)
    assert _invoke(**args)["ok"]
    frozen = _snapshot(db, bank)
    [row] = tools.list_payments({"payment_type": "expense"})["payments"]
    assert "expense_allocations" not in row and "expense_allocations" not in _invoke(**args, dry_run=True)
    assert tools.list_payments({"payment_type": "purchase"})["payments"] == []
    assert _snapshot(db, bank) == frozen
