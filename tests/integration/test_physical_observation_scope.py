"""Common real-HTTP observation: actual persisted facts, strict rollback and audits."""
import json
from decimal import Decimal

import pytest
from sqlalchemy import event

import models
from helpers import get_account_id, headers
from models_finance import AccountMove

pytestmark = pytest.mark.integration


def _expense(**extra):
    return {"category": "办公用品", "functional_category": "管理费用",
            "amount": "58.00", "expense_date": "2026-08-01",
            "payment_method": "company", "description": "合成物理实际观察",
            "request_id": "actual-expense-58", **extra}


def _shape(db, aid):
    db.expire_all()
    return (db.query(models.Expense).filter_by(account_id=aid).count(),
            db.query(models.PersonalAdvance).filter_by(account_id=aid).count(),
            db.query(AccountMove).count(),
            db.query(models.AuditLog).filter_by(account_id=aid).count())


def test_expense_real_fact_and_audit_from_persisted_values(client, db):
    aid = get_account_id()
    body = _expense()
    before = _shape(db, aid)
    saved = client.post("/api/expenses", headers=headers(aid), json=body)
    assert saved.status_code == 200, saved.text
    identity = saved.json()["entity_id"]
    row = db.get(models.Expense, identity)
    assert row.category == body["category"] and row.functional_category == body["functional_category"]
    assert row.description == body["description"] and row.image_url == ""
    assert row.amount_l1 == Decimal("58.00")
    audit = db.query(models.AuditLog).filter_by(
        account_id=aid, entity_type="expenses", entity_id=identity, action="create").one()
    after = json.loads(audit.after_data)
    assert after["category"] == row.category and after["description"] == row.description
    assert after["image_url"] == "" and after["amount_l1"] == 58
    assert _shape(db, aid) == (before[0] + 1, before[1], before[2] + 1, before[3] + 1)
    retry = client.post("/api/expenses", headers=headers(aid), json=body)
    assert retry.status_code == 200, retry.text
    assert retry.json()["entity_id"] == identity
    assert retry.json()["changes"]["replayed"] is True
    conflict = client.post("/api/expenses", headers=headers(aid), json={**body, "category": "房租"})
    assert conflict.status_code == 409, conflict.text
    assert _shape(db, aid) == (before[0] + 1, before[1], before[2] + 1, before[3] + 1)


def test_synthetic_wrong_written_expense_fact_never_matches_requested_value(client, db):
    aid = get_account_id()
    before = _shape(db, aid)

    def wrong_category(_mapper, _connection, target):
        # Deliberately emulate a faulty write adapter only within this synthetic test.
        target.category = "房租"

    event.listen(models.Expense, "before_insert", wrong_category)
    try:
        result = client.post("/api/expenses", headers=headers(aid), json=_expense())
        assert result.status_code == 422, result.text
        assert result.json()["error"]["code"] == "RULE_VIOLATION"
    finally:
        event.remove(models.Expense, "before_insert", wrong_category)
    assert _shape(db, aid) == before


def test_rename_audit_contains_true_distinct_before_and_after(client, db):
    aid = get_account_id()
    old = db.get(models.Account, aid)
    old_name, old_uid = old.name, old.ledger_uid
    count = db.query(models.AuditLog).filter_by(
        account_id=aid, entity_type="accounts", entity_id=aid, action="update").count()
    changed = client.put(f"/api/accounts/{aid}", headers=headers(aid), json={"name": "合成新账套名"})
    assert changed.status_code == 200, changed.text
    db.expire_all()
    new = db.get(models.Account, aid)
    assert new.name == "合成新账套名" and new.ledger_uid == old_uid
    rows = db.query(models.AuditLog).filter_by(
        account_id=aid, entity_type="accounts", entity_id=aid, action="update").order_by(models.AuditLog.id).all()
    assert len(rows) == count + 1
    log = rows[-1]
    before, after = json.loads(log.before_data), json.loads(log.after_data)
    assert before["name"] == old_name and after["name"] == new.name
    assert before["ledger_uid"] == after["ledger_uid"] == old_uid
    assert "name" in json.loads(log.changed_fields)


def test_direct_private_expense_link_uses_actual_name_and_same_key_rejects_change(client, db):
    aid = get_account_id()
    body = _expense(payment_method="private_advance", advancer_name="合成人员甲",
                    advance_date="2026-08-01", request_id="actual-private-expense")
    before = _shape(db, aid)
    saved = client.post("/api/expenses", headers=headers(aid), json=body)
    assert saved.status_code == 200, saved.text
    identity = saved.json()["entity_id"]
    advance = db.query(models.PersonalAdvance).filter_by(account_id=aid,
        settled_entity_type="expense_direct", settled_entity_id=identity).one()
    assert advance.advancer_name == "合成人员甲" and advance.amount_l2 == 58
    assert str(advance.advance_date_l1.date()) == "2026-08-01"
    assert _shape(db, aid)[:3] == (before[0] + 1, before[1] + 1, before[2] + 1)
    actual_count = _shape(db, aid)
    again = client.post("/api/expenses", headers=headers(aid), json=body)
    assert again.status_code == 200, again.text
    assert again.json()["entity_id"] == identity
    wrong = client.post("/api/expenses", headers=headers(aid), json={**body, "advancer_name": "合成人员乙"})
    assert wrong.status_code == 409, wrong.text
    assert _shape(db, aid) == actual_count
