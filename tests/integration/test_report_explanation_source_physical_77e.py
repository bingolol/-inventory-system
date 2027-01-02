"""Real explanation source-link identity and exact transaction effect proofs."""
from decimal import Decimal as D

import pytest
from helpers import get_entity_id
from models import Expense
from models_reporting import ReportExplanationDraft, ReportSourceLink

ANCHOR = "quarterly:2026-07-01:2026-09-30"
AUDIT = {"audit_logs", "operation_logs"}


def _rows(db, excluded=()):
    from database import Base
    with db.get_bind().connect() as conn:
        return {table.name: sorted(map(repr, conn.execute(table.select()).all()))
                for table in Base.metadata.sorted_tables if table.name not in excluded}


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _scope(client, account_id=1):
    book = next(item for item in _ok(client.get("/api/accounts")) if item["id"] == account_id)
    assert book["ledger_uid"] and book["membership_generation"] == "workspace_admin"
    return {"X-Account-ID": str(account_id), "X-Ledger-UID": book["ledger_uid"],
            "X-Ledger-Revision": str(book["lifecycle_revision"]),
            "X-Ledger-Grant": book["membership_generation"]}


def _actual_expense(client, h, *, amount="35.00", description="合成费用真实来源"):
    return get_entity_id(_ok(client.post("/api/expenses", headers=h, json={
        "functional_category": "管理费用", "category": "房租", "amount": amount,
        "expense_date": "2026-08-05", "payment_method": "company", "payment_status": "unpaid",
        "description": description})))


def _warning_and_draft(client, h, expense_id):
    entered = _ok(client.post("/api/report-warnings", headers=h, json={
        "source": "external_tax_page", "report_type": "quarterly",
        "period_start": "2026-07-01", "period_end": "2026-09-30", "anchor_key": ANCHOR,
        "item": {"row_code": "IS-14", "column_code": "cumulative_amount",
                 "field_label": "管理费用", "current_value": "100.00", "expected_value": "99.99",
                 "unit": "元", "category": "pending_confirm", "source_text": "外部四舍五入尾差"}}))
    warning_id = entered["created"][0]
    preview = _ok(client.post("/api/report-explanations/draft", headers=h,
                              json={"warning_id": warning_id}))
    return {"warning_id": warning_id, "target_key": preview["target_key"],
            "title": preview["title"], "body_markdown": preview["body_markdown"],
            "body_plain": preview["body_plain"], "rule_ids": preview["rule_ids"],
            "source_refs": [{"source_type": "expense", "source_id": expense_id, "role": "evidence",
                             "amount": "35.00", "period": "2026-08", "as_of": "2026-08-05",
                             "verification": "confirmed", "note": "实际同账费用原件"}]}


def test_same_book_actual_expense_link_and_canonical_explanation_target(client, db):
    h = _scope(client)
    expense_id = _actual_expense(client, h)
    assert expense_id > 0
    payload = _warning_and_draft(client, h, expense_id)
    db.rollback()
    expense = db.get(Expense, expense_id)
    assert expense.account_id == 1 and expense.amount_l1 == D("35.00")
    db.rollback()
    before = _rows(db)
    result = _ok(client.post("/api/report-explanations", headers=h, json=payload))
    identity = result["id"]
    key = f"explanation:{identity}"
    db.rollback()
    draft = db.get(ReportExplanationDraft, identity)
    assert draft.account_id == 1 and draft.warning_id == payload["warning_id"]
    link = db.query(ReportSourceLink).filter_by(account_id=1, target_type="explanation").one()
    assert link.target_key == key and link.source_type == "expense" and link.source_id == str(expense_id)
    assert link.amount == D("35.00") and link.role == "evidence" and link.verification == "confirmed"
    assert link.period == "2026-08" and link.as_of == "2026-08-05" and link.note == "实际同账费用原件"
    db.rollback()
    returned = _ok(client.get("/api/report-source-links", headers=h,
        params={"target_type": "explanation", "target_key": key}))["items"]
    assert len(returned) == 1 and str(returned[0]["source_id"]) == str(expense_id)
    after = _rows(db)
    allowed = AUDIT | {"report_source_links", "report_explanation_drafts"}
    assert {k: v for k, v in before.items() if k not in allowed} == {
        k: v for k, v in after.items() if k not in allowed}
    assert len(after["report_source_links"]) == len(before["report_source_links"]) + 1
    assert len(after["report_explanation_drafts"]) == len(before["report_explanation_drafts"]) + 1


def test_foreign_real_expense_cannot_become_local_explanation_evidence(client, db):
    h = _scope(client)
    other = get_entity_id(_ok(client.post("/api/accounts", headers=h, json={
        "name": "合成其他账套来源", "code": "REPORT-EVIDENCE-OTHER", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "initial_effective_date": "2026-01-01"})))
    assert other != 1
    foreign = _actual_expense(client, _scope(client, other))
    db.rollback()
    assert db.get(Expense, foreign).account_id == other
    db.rollback()
    payload = _warning_and_draft(client, h, foreign)
    before = _rows(db, AUDIT)
    result = client.post("/api/report-explanations", headers=h, json=payload)
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "REPORT_CONTRACT_INVALID"
    assert _rows(db, AUDIT) == before
    db.rollback()
    assert db.query(ReportExplanationDraft).count() == 0
    assert db.query(ReportSourceLink).filter_by(target_type="explanation").count() == 0


@pytest.mark.parametrize("changed", ["target_key", "source_id"])
def test_physical_unapproved_explanation_link_is_rolled_back(client, db, monkeypatch, changed):
    from services import report_contract as rc

    h = _scope(client)
    actual = _actual_expense(client, h)
    alternative = _actual_expense(client, h, amount="36.00", description="合成另一真实费用")
    assert actual != alternative
    payload = _warning_and_draft(client, h, actual)
    before = _rows(db, AUDIT)
    real_add = rc.add_source_links
    stored = []

    def write_other_link(db, account_id, target_type, target_key, refs):
        if target_type == "explanation":
            assert len(refs) == 1
            if changed == "target_key":
                target_key = f"explanation:wrong:{target_key.rsplit(':', 1)[-1]}"
            else:
                refs = [refs[0].model_copy(update={"source_id": alternative})]
            result = real_add(db, account_id, target_type, target_key, refs)
            stored.extend((row.id, row.target_key, row.source_id) for row in result)
            return result
        return real_add(db, account_id, target_type, target_key, refs)

    monkeypatch.setattr(rc, "add_source_links", write_other_link)
    rejected = client.post("/api/report-explanations", headers=h, json=payload)
    assert stored and stored[0][0] > 0
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "RULE_VIOLATION" and error["data"]["stage"] == "pre_commit"
    violations = error["data"]["violations"]
    assert any(v["field"] == "report_source_links" and v["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT"
               for v in violations), error
    assert any(v["field"] == "report_source_links" and v["rule_id"] == "EFFECT_CARDINALITY"
               and v["detail"] == "link_explanation_0" for v in violations), error
    assert _rows(db, AUDIT) == before
    db.rollback()
    assert db.query(ReportExplanationDraft).count() == 0
    assert db.query(ReportSourceLink).filter_by(target_type="explanation").count() == 0

def test_warning_draft_preview_wire_has_all_six_consumed_fields_and_no_business_write(client, db):
    h = _scope(client)
    original_url = "https://example.invalid/synthetic-warning-source"
    entered = _ok(client.post("/api/report-warnings", headers=h, json={
        "source": "external_tax_page", "report_type": "quarterly",
        "period_start": "2026-07-01", "period_end": "2026-09-30", "anchor_key": ANCHOR,
        "source_url": original_url, "source_date": "2026-09-30",
        "item": {"row_code": "IS-14", "column_code": "cumulative_amount",
                 "field_label": "管理费用", "current_value": "100.00", "expected_value": "99.99",
                 "unit": "元", "category": "pending_confirm", "source_text": "合成原文费用尾差"}}))
    warning_id, = entered["created"]
    db.rollback()
    before = _rows(db, AUDIT | {"auth_audit_logs"})
    data = _ok(client.post("/api/report-explanations/draft", headers=h, json={"warning_id": warning_id}))
    fields = {"title", "target_key", "body_plain", "body_markdown"}
    assert set(data) == fields | {"rule_ids", "source_refs"}
    assert all(isinstance(data[key], str) and data[key] for key in fields)
    assert data["target_key"] == "income_statement:IS-14"
    assert "合成原文费用尾差" in data["body_plain"]
    assert isinstance(data["rule_ids"], list) and isinstance(data["source_refs"], list)
    assert any(row["source_type"] == "user_statement" and str(row["source_id"]) == original_url
               for row in data["source_refs"])
    wrong = client.post("/api/report-explanations/draft", headers=h, json={"warning_id": warning_id + 1000000})
    assert wrong.status_code == 404, wrong.text
    assert set(wrong.json()) != set(data)
    db.rollback()
    assert _rows(db, AUDIT | {"auth_audit_logs"}) == before
