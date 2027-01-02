"""Actual HTTP manual report decisions, exact persisted JSON and rollback evidence."""
import pytest

from models_todos import TodoDecision
from models_reporting import ReportWarning
from test_support.auth import TEST_ADMIN_USERNAME

ANCHOR = "quarterly:2026-07-01:2026-09-30"
ALLOWED = {"report_warnings", "todo_decisions", "operation_logs", "audit_logs"}
AUDIT = {"operation_logs", "audit_logs"}


def _rows(db, except_tables=()):
    from database import Base
    with db.get_bind().connect() as conn:
        return {table.name: sorted(map(repr, conn.execute(table.select()).all()))
                for table in Base.metadata.sorted_tables if table.name not in except_tables}


def _scope(client):
    response = client.get("/api/accounts")
    assert response.status_code == 200, response.text
    row = next(item for item in response.json() if item["id"] == 1)
    assert row["membership_generation"] == "workspace_admin" and row["ledger_uid"]
    return {"X-Account-ID": "1", "X-Ledger-UID": row["ledger_uid"],
            "X-Ledger-Revision": str(row["lifecycle_revision"]),
            "X-Ledger-Grant": row["membership_generation"]}


def _new_warning(client, h):
    created = client.post("/api/report-warnings", headers=h, json={
        "source": "external_tax_page", "report_type": "quarterly",
        "period_start": "2026-07-01", "period_end": "2026-09-30",
        "anchor_key": ANCHOR, "source_date": "2026-10-27",
        "source_url": "https://example.invalid/synthetic-rounding",
        "item": {"row_code": "IS-14", "column_code": "cumulative_amount",
                 "field_label": "管理费用", "current_value": "100.00",
                 "expected_value": "99.99", "unit": "元",
                 "category": "pending_confirm",
                 "source_text": "合成外部页面真实四舍五入尾差"}})
    assert created.status_code == 200, created.text
    key = created.json()["created"][0]
    listed = client.get("/api/report-warnings", headers=h, params={"anchor_key": ANCHOR})
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == key)
    assert row["status"] == "open" and row["decision_revision"] == 0
    return key, row["fingerprint"]


def _post(client, h, key, fingerprint, decision, reason, revision=0):
    return client.post(f"/api/report-warnings/{key}/decision", headers=h, json={
        "warning_id": key, "expected_revision": revision,
        "expected_fingerprint": fingerprint, "decision": decision, "reason": reason})


def test_actual_valid_decision_has_exact_persisted_reason_and_no_financial_writes(client, db):
    h = _scope(client)
    key, fingerprint = _new_warning(client, h)
    prior = _rows(db)
    reason = "合成明确原因：外部四舍五入一分钱，已核验原提示"
    result = _post(client, h, key, fingerprint, "waive", reason)
    assert result.status_code == 200, result.text
    assert result.json()["decision_revision"] == 1
    db.rollback()
    actual = db.query(TodoDecision).one()
    assert (actual.account_id, actual.task_key, actual.revision, actual.fingerprint, actual.operator) == (
        1, f"report-warning:{key}", 1, fingerprint, TEST_ADMIN_USERNAME)
    assert actual.payload["decision"] == "waive" and actual.payload["reason"] == reason
    assert db.get(ReportWarning, key).status == "waived"
    assert actual.payload["evidence_refs"] == []
    db.rollback()
    after = _rows(db)
    assert {n: r for n, r in prior.items() if n not in ALLOWED} == {
        n: r for n, r in after.items() if n not in ALLOWED}
    assert len(after["todo_decisions"]) == len(prior["todo_decisions"]) + 1
    # Same submitted optimistic lock cannot append a second decision.
    repeated = _post(client, h, key, fingerprint, "waive", reason)
    assert repeated.status_code == 409, repeated.text
    assert repeated.json()["error"]["code"] == "TODO_STALE"
    assert _rows(db, AUDIT) == {name: rows for name, rows in after.items() if name not in AUDIT}


@pytest.mark.parametrize("changed", ["decision", "reason"])
def test_actual_unrequested_json_field_is_rejected_by_physical_guard(client, db, monkeypatch, changed):
    """An actual altered SQL insert must roll back; matching caller input is not evidence."""
    from services import report_contract as rc

    h = _scope(client)
    key, fingerprint = _new_warning(client, h)
    stable = _rows(db, AUDIT)
    real_append = rc.append_decision
    observed = []

    def real_insert_different_payload(db, account_id, task_key, expected_revision,
                                      expected_fingerprint, payload, operator):
        wrong = dict(payload)
        wrong[changed] = ("waive" if changed == "decision"
                          else "未获授权的另一份处理理由")
        # Use exactly the existing real append service, retaining its task,
        # user, scope, physical write observation and optimistic lock.
        row = real_append(db, account_id, task_key, expected_revision,
                          expected_fingerprint, wrong, operator)
        observed.append((row.id, wrong[changed]))
        return row

    monkeypatch.setattr(rc, "append_decision", real_insert_different_payload)
    result = _post(client, h, key, fingerprint,
                   "explainable", "实际授权：核对一分钱外部换算尾差")
    assert observed and observed[0][0] > 0
    assert result.status_code == 422, result.text
    body = result.json()["error"]
    assert body["code"] == "RULE_VIOLATION"
    assert body["data"]["stage"] == "pre_commit"
    violations = body["data"]["violations"]
    assert any(item["field"] == "todo_decisions" and item["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT"
               for item in violations), body
    assert any(item["field"] == "todo_decisions" and item["rule_id"] == "EFFECT_CARDINALITY"
               and item["detail"] == "decision_append" for item in violations), body
    assert _rows(db, AUDIT) == stable
    db.rollback()
    assert db.query(TodoDecision).count() == 0 and db.get(ReportWarning, key).status == "open"
