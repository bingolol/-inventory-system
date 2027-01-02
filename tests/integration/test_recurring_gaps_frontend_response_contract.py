"""Actual read-only wire facts behind the recurring-expense reminder."""
from uuid import uuid4

from helpers import get_entity_id
from tests.integration.test_ledger_identity import _headers, _new, _physical_snapshot
from tests.integration.test_recurring_expense_voucher_ownership import _expense

GAPS = "/api/recurring-expense-plans/gaps"
PERIOD = "2026-06"


def _read(client, book, period=PERIOD):
    response = client.get(GAPS, params={"period": period}, headers=_headers(book))
    assert response.status_code == 200, response.text
    return response.json()


def _plan(client, book, *, category, kind, amount):
    created = client.post("/api/recurring-expense-plans", headers=_headers(book), json={
        "category": category, "functional_category": "管理费用",
        "period_start": PERIOD, "period_end": PERIOD, "amount_kind": kind,
        "amount": amount, "fact_source": "合成测试已明确来源的真实月度计划", "request_id": uuid4().hex,
    })
    assert created.status_code == 200, created.text
    return get_entity_id(created.json())


def _read_only_snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


def test_recurring_reminder_actual_wire_empty_pending_and_linked_sources(client, db, fresh_tables):
    book = _new(client, "合成周期缺漏甲")
    other = _new(client, "合成周期缺漏乙")
    empty = _read(client, book)
    assert set(empty) == {"period", "items", "total", "pending_count", "review_required_count", "coverage_note"}
    assert empty["period"] == PERIOD and empty["items"] == []
    assert empty["total"] == empty["pending_count"] == empty["review_required_count"] == 0
    assert "没有计划就不猜" in empty["coverage_note"]

    pending_id = _plan(client, book, category="房租", kind="unknown", amount=None)
    linked_id = _plan(client, book, category="水电", kind="confirmed", amount="120.00")
    expense, voucher = _expense(client, db, book, amount="120.00", category="水电")
    expense_id, voucher_id, voucher_name = expense.id, voucher.id, voucher.name
    before = _read_only_snapshot(db)
    actual = _read(client, book)
    assert actual["period"] == PERIOD and actual["total"] == 2 and actual["pending_count"] == 1
    assert actual["review_required_count"] == 0
    rows = {item["plan_id"]: item for item in actual["items"]}
    assert set(rows) == {pending_id, linked_id}
    pending = rows[pending_id]
    assert pending["category"] == "房租" and pending["state"] == "pending"
    assert pending["amount"] is None and pending["amount_kind_label"] == "金额未知"
    assert "不按 0 计" in pending["impact"] and pending["expense_id"] is None
    linked = rows[linked_id]
    assert linked["state"] == "expense_linked" and linked["link_source"] == "auto"
    assert linked["amount"] == 120 and linked["expense_id"] == expense_id
    assert linked["voucher"]["id"] == voucher_id and linked["voucher"]["name"] == voucher_name
    assert "cancellable" not in linked or linked["cancellable"] is False
    assert _read(client, other) == empty
    future = _read(client, book, "2026-07")
    assert future == {**empty, "period": "2026-07"}
    invalid = client.get(GAPS, params={"period": "2026-13"}, headers=_headers(book))
    assert invalid.status_code == 422, invalid.text
    assert _read_only_snapshot(db) == before

    mark = {"plan_id": pending_id, "period": PERIOD, "state": "not_applicable", "notes": "合成确认本月不适用"}
    foreign = client.post("/api/recurring-expense-plans/periods", json=mark, headers=_headers(other))
    assert foreign.status_code == 404, foreign.text
    outside = client.post("/api/recurring-expense-plans/periods", json={**mark, "period": "2026-07"},
                          headers=_headers(book))
    assert outside.status_code == 422, outside.text
    assert _read_only_snapshot(db) == before

    accepted = client.post("/api/recurring-expense-plans/periods", json=mark, headers=_headers(book))
    assert accepted.status_code == 200, accepted.text
    after = _read(client, book)
    assert after["total"] == 2 and after["pending_count"] == 0
    assert next(row for row in after["items"] if row["plan_id"] == pending_id)["state"] == "not_applicable"
    assert next(row for row in after["items"] if row["plan_id"] == linked_id) == linked


    # Explicit association is a separate real GET wire branch. Its operator,
    # date, source type, cancel capability and original voucher fields are
    # consumed by the component template, not guessed on the frontend.
    relink = client.post("/api/recurring-expense-plans/links", headers=_headers(book), json={
        "plan_id": linked_id, "expense_id": expense_id,
        "items": [{"period": PERIOD, "amount": "120.00"}],
        "notes": "合成确认真实费用对应原期", "request_id": uuid4().hex,
    })
    assert relink.status_code == 200, relink.text
    saved = _read_only_snapshot(db)
    readback = _read(client, book)
    explicit = next(row for row in readback["items"] if row["plan_id"] == linked_id)
    assert explicit["category"] == "水电" and explicit["state"] == "expense_linked"
    assert explicit["amount_kind_label"] == "已确认金额" and explicit["amount"] == 120
    assert explicit["link_source"] == "explicit" and explicit["cancellable"] is True
    assert isinstance(explicit["linked_by"], str) and explicit["linked_by"]
    assert isinstance(explicit["linked_at"], str) and len(explicit["linked_at"]) >= 10
    assert explicit["voucher"] == linked["voucher"]
    assert explicit["expense_id"] == expense_id and explicit["impact"]
    assert _read(client, other) == empty
    assert _read_only_snapshot(db) == saved
