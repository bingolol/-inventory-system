"""A recurring expense reminder may link only the selected book's real posted voucher."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from helpers import get_entity_id
from models import Expense
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.general_ledger_identity import get_existing_ledger_id
from tests.integration.test_ledger_identity import _default, _headers, _new, _physical_snapshot, _scoped
from test_support.auth import ensure_test_user, test_auth_headers as authenticated_headers

DAY = "2026-06-05"
PERIOD = "2026-06"
GAPS = f"/api/recurring-expense-plans/gaps?period={PERIOD}"


def _expense(client, db, book, *, amount, category):
    response = _scoped(client, "POST", "/api/expenses", book, json={
        "category": category, "functional_category": "管理费用",
        "amount": amount, "expense_date": DAY, "payment_method": "company",
        "description": "合成周期费用原件", "request_id": uuid4().hex,
    })
    assert response.status_code == 200, response.text
    eid = get_entity_id(response.json())
    db.expire_all()
    ledger = get_existing_ledger_id(db, book["id"])
    row = db.get(Expense, eid)
    assert row.account_id == book["id"] and row.amount_l1 == Decimal(amount)
    move = db.query(AccountMove).filter_by(ledger_id=ledger, source_type="expense",
        source_id=eid, state="posted", is_reversal=False).one()
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger).all()
    assert {account.code: line.debit_l2 - line.credit_l2 for line, account in lines} == {
        "6601": Decimal(amount), "2202": -Decimal(amount)}
    return row, move


def _plan(client, book):
    response = _scoped(client, "POST", "/api/recurring-expense-plans", book, json={
        "category": "水电", "functional_category": "管理费用",
        "period_start": PERIOD, "period_end": PERIOD, "amount_kind": "confirmed",
        "amount": "120.00", "fact_source": "合成实际周期计划",
    })
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _member(client, db, book):
    user = ensure_test_user(db, account_id=book["id"], username="recurring-read-member",
                            role="user", password="synthetic-recurring-member-password")
    auth = authenticated_headers(db=db, account_id=book["id"], username=user.username)
    listed = client.request("GET", "/api/accounts", headers=auth, bind_ledger=False)
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [book["id"]]
    return {**_headers(book), **auth}


def _sdk_read(db, member_headers, book, monkeypatch):
    """MCP shares the genuine selected-ledger read handler, not a fake result."""
    from mcp_server import account_context, tools
    from test_support.ledger_binding import discovered_test_selection

    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", member_headers["Authorization"].removeprefix("Bearer "))
    monkeypatch.setenv("INVENTORY_MCP_PAIRING_ID", "")
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    context = tools.get_connection_context({})
    assert {row["id"] for row in context["accounts"]} == {book["id"]}
    tools.set_current_account(discovered_test_selection(
        tools, {"account_id": book["id"], "instance_id": context["identity"]["instance_id"]}))
    db.rollback()
    return tools


@pytest.mark.parametrize("history", [
    "valid",
    "foreign_earlier",
    "foreign_only",
    "draft_earlier",
    "draft_only",
    "duplicate",
])
def test_recurring_gap_never_selects_foreign_draft_or_ambiguous_voucher(client, db, monkeypatch, history):
    a = _default(client)
    b = _new(client, "周期费用独立乙账")
    other, foreign = _expense(client, db, b, amount="888.00", category="水电")
    _, local_earlier = _expense(client, db, a, amount="67.00", category="房租")
    expense, original = _expense(client, db, a, amount="120.00", category="水电")
    aid, eid, original_id, foreign_id, earlier_id = a["id"], expense.id, original.id, foreign.id, local_earlier.id
    assert foreign_id < earlier_id < original_id
    expected = {"id": original.id, "name": original.name, "date": date.fromisoformat(DAY).isoformat()}
    plan = _plan(client, a)
    # Explicit association and automatic category matching share the same read.
    if history in ("foreign_earlier", "foreign_only"):
        linked = _scoped(client, "POST", "/api/recurring-expense-plans/links", a, json={
            "plan_id": plan, "expense_id": eid,
            "items": [{"period": PERIOD, "amount": "120.00"}],
            "notes": "明确合成原费用属期关联", "request_id": uuid4().hex,
        })
        assert linked.status_code == 200, linked.text
    else:
        assert history in ("valid", "draft_earlier", "draft_only", "duplicate")
    db.rollback()
    source = db.get_bind()
    source_before = _physical_snapshot(source)

    # Create the anomalous evidence only in a separate initialized historical copy.
    if history == "foreign_earlier":
        db.load_history((foreign, {"source_id": eid}))
        assert db.get(AccountMove, foreign_id).source_id == eid
    elif history == "foreign_only":
        db.load_history((foreign, {"source_id": eid}), (original, {"source_id": other.id}))
        expected = None
        assert db.get(AccountMove, original_id).source_id == other.id
    elif history == "draft_earlier":
        db.load_history((local_earlier, {"state": "draft", "source_id": eid}))
        assert db.get(AccountMove, earlier_id).state == "draft"
    elif history == "draft_only":
        db.load_history((original, {"state": "draft"}))
        expected = None
        assert db.get(AccountMove, original_id).state == "draft"
    elif history == "duplicate":
        db.load_history((local_earlier, {"source_id": eid}))
        expected = None
        assert db.get(AccountMove, earlier_id).source_id == eid
    else:
        assert history == "valid" and original_id != foreign_id

    auth = _member(client, db, a)
    # The selected A-only member cannot read B even when B's history points at A's numeric ID.
    forbidden = client.request("GET", GAPS, headers={**_headers(b), "Authorization": auth["Authorization"]},
                               bind_ledger=False)
    assert forbidden.status_code == 403, forbidden.text
    mcp = _sdk_read(db, auth, a, monkeypatch)
    before = _physical_snapshot(db.get_bind())
    result = client.request("GET", GAPS, headers=auth, bind_ledger=False)
    assert result.status_code == 200, result.text
    item = next(row for row in result.json()["items"] if row["plan_id"] == plan)
    assert item["state"] == "expense_linked" and item["expense_id"] == eid
    assert item["link_source"] == ("explicit" if history in ("foreign_earlier", "foreign_only") else "auto")
    sdk = mcp.list_recurring_expense_gaps({"period": PERIOD})
    assert sdk["ok"] is True, sdk
    sdk_item = next(row for row in sdk["result"]["items"] if row["plan_id"] == plan)
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    if history != "valid":
        assert _physical_snapshot(source) == source_before
    else:
        assert item["voucher"] == expected and sdk_item["voucher"] == expected
    assert (item["voucher"], sdk_item["voucher"]) == (expected, expected), (
        history, aid, eid, original_id, foreign_id, earlier_id, item["voucher"], sdk_item["voucher"])
