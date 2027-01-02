"""Real authorized payment/split/reversal commits compare each stored GL amount.

Deliberate faults alter only the execution-side voucher layout, never the
intent, expected permits, authentication or observer.
"""
from collections import Counter
from decimal import Decimal

import pytest

import models
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount,
    LedgerAccountBalance, VoucherSequence,
)
from services.journal_layout import JournalLayoutBuilder
from operation_result import EntityType
from helpers import get_entity_id
from test_support.auth import TEST_ADMIN_USERNAME
from tests.integration.test_cash_entry_parity import (
    HEADERS, _create_expense, _payment_payload, _seed_bank,
)

D = Decimal


def _snapshot(db):
    db.expire_all()
    tables = (
        models.Expense, models.Payment, models.ExpensePaymentAllocation,
        models.BankAccount, models.BankTransaction, models.PersonalAdvance,
        models.OperationLog, models.AuditLog, AccountMove, AccountMoveLine,
        AccountPartialReconcile, LedgerAccountBalance, VoucherSequence,
    )
    state = {
        table.__tablename__: tuple(tuple(getattr(row, c.key) for c in table.__table__.columns)
                                   for row in db.query(table).order_by(*table.__table__.primary_key.columns))
        for table in tables
    }
    db.rollback()
    return state


def _split_payload(client):
    bank_id = _seed_bank(client)
    first = _create_expense(client, "120.00")
    second = _create_expense(client, "120.00")
    payload = _payment_payload(first, bank_account_id=bank_id, amount="100.00",
        idempotency_key=f"exact-money-{first}-{second}",
        expense_allocations=[
            {"expense_id": first, "amount": "40.00"},
            {"expense_id": second, "amount": "60.00"},
        ])
    return payload, first, second


def _lines(db, payment_id, *, reversal):
    db.expire_all()
    move = db.query(AccountMove).filter_by(source_type="payment", source_id=payment_id,
        is_reversal=reversal, state="posted").one()
    rows = db.query(LedgerAccount.code, AccountMoveLine.partner_id, AccountMoveLine.partner_type,
        AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, LedgerAccount.id == AccountMoveLine.ledger_account_id
    ).filter(AccountMoveLine.move_id == move.id).all()
    return move, Counter(tuple(row) for row in rows)


def _assert_amount_rejection(response, reached, before, db):
    assert reached, "fault must reach the actual posting, not an earlier guard"
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "RULE_VIOLATION"
    assert error["data"]["stage"] == "pre_commit", error
    assert any(v["field"] == "account_move_lines"
        and v["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT"
        for v in error["data"]["violations"]), error
    after = _snapshot(db)
    # The root transaction rolls back all business effects, including all
    # success audits. The separate rejection audit must survive exactly once.
    log_table = models.OperationLog.__tablename__
    before_logs, after_logs = before[log_table], after[log_table]
    assert len(after_logs) == len(before_logs) + 1
    assert after_logs[:-1] == before_logs
    log = dict(zip((c.key for c in models.OperationLog.__table__.columns), after_logs[-1], strict=True))
    assert log["id"] > max(row[0] for row in before_logs)
    assert (log["account_id"], log["operation"], log["entity_type"], log["entity_id"], log["operator"]) == (
        int(HEADERS["X-Account-ID"]), "failed", "pre_commit_check", 0, TEST_ADMIN_USERNAME)
    assert "RULE_VIOLATION" in log["detail"] and "整笔回滚" in log["detail"]
    assert log["business_source"] is None and log["created_at"] is not None
    assert {key: rows for key, rows in after.items() if key != log_table} == {
        key: rows for key, rows in before.items() if key != log_table}


def test_same_account_distinct_partner_amounts_and_exact_reversal(client, db, fresh_tables):
    payload, first, second = _split_payload(client)
    response = client.post("/api/payments", headers=HEADERS, json=payload)
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())
    move, rows = _lines(db, payment_id, reversal=False)
    assert rows == Counter({
        ("2202", first, "expense", D("40"), D("0")): 1,
        ("2202", second, "expense", D("60"), D("0")): 1,
        ("1002", None, None, D("0"), D("100")): 1,
    })
    original_id = move.id
    before_replay = _snapshot(db)
    again = client.post("/api/payments", headers=HEADERS, json=payload)
    assert again.status_code == 200 and get_entity_id(again.json()) == payment_id, again.text
    assert _snapshot(db) == before_replay
    response = client.post(f"/api/payments/{payment_id}/reverse", headers=HEADERS)
    assert response.status_code == 200, response.text
    reverse, mirrored = _lines(db, payment_id, reversal=True)
    assert reverse.reversed_entry_id == original_id
    assert mirrored == Counter({(code, partner, kind, credit, debit): count
                                for (code, partner, kind, debit, credit), count in rows.items()})


@pytest.mark.parametrize("fault", ["balanced-total", "same-total-wrong-allocation"])
def test_balanced_wrong_posted_amounts_are_rejected(client, db, monkeypatch, fresh_tables, fault):
    payload, first, second = _split_payload(client)
    before = _snapshot(db)
    original = JournalLayoutBuilder.build
    reached = []

    def faulty_build(builder, move_type, source):
        lines, journal, validation = original(builder, move_type, source)
        # The plan has no Payment ID yet; actual execution carries its new ID.
        if move_type != EntityType.PAYMENT or source.get("source_id") is None:
            return lines, journal, validation
        debit = {line.get("partner_id"): line for line in lines if line["account_code"] == "2202"}
        assert debit[first]["debit"] == D("40") and debit[second]["debit"] == D("60")
        debit[first]["debit"] -= D("1")
        if fault == "same-total-wrong-allocation":
            debit[second]["debit"] += D("1")
        else:
            bank = next(line for line in lines if line["account_code"] == "1002")
            bank["credit"] -= D("1")
        assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines)
        reached.append(source["source_id"])
        return lines, journal, validation

    monkeypatch.setattr(JournalLayoutBuilder, "build", faulty_build)
    response = client.post("/api/payments", headers=HEADERS, json=payload)
    _assert_amount_rejection(response, reached, before, db)


def test_balanced_wrong_reversal_amount_rolls_back_all_mirrors(client, db, monkeypatch, fresh_tables):
    payload, first, second = _split_payload(client)
    response = client.post("/api/payments", headers=HEADERS, json=payload)
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())
    before = _snapshot(db)
    original = JournalLayoutBuilder.build
    reached = []

    def faulty_build(builder, move_type, source):
        lines, journal, validation = original(builder, move_type, source)
        # The permit builder only supplies original_move_id. A real reversing
        # post supplies source_model/source_id and cannot change the original.
        if move_type != EntityType.REVERSE_ENTRY or source.get("source_id") != payment_id:
            return lines, journal, validation
        credits = {line.get("partner_id"): line for line in lines if line["account_code"] == "2202"}
        assert credits[first]["credit"] == D("40") and credits[second]["credit"] == D("60")
        credits[first]["credit"] -= D("1")
        credits[second]["credit"] += D("1")
        assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines)
        reached.append(source["source_id"])
        return lines, journal, validation

    monkeypatch.setattr(JournalLayoutBuilder, "build", faulty_build)
    response = client.post(f"/api/payments/{payment_id}/reverse", headers=HEADERS)
    _assert_amount_rejection(response, reached, before, db)
