"""Actual business paths retain one authoritative audit after obsolete listeners are removed."""
import models
from tests.factories import create_version, headers, review_body, upload
from tests.helpers import get_account_id, get_entity_id, uniq


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _logs(db, entity, identity, operation=None):
    db.expire_all()
    query = db.query(models.OperationLog).filter_by(
        account_id=get_account_id(), entity_type=entity, entity_id=identity)
    if operation is not None:
        query = query.filter_by(operation=operation)
    return query.order_by(models.OperationLog.id).all()


def test_saved_report_and_evidence_review_have_real_contract_audit(client, db):
    version = create_version(client)
    logs = _logs(db, "report_version", version["id"], "create")
    assert len(logs) == 1
    assert logs[0].operator
    assert logs[0].business_source["snapshot_sha256"] == version["snapshot_sha256"]
    assert logs[0].business_source["period_start"] == version["period_start"]

    evidence, original = upload(client, version)
    saved = _logs(db, "report_evidence", evidence["id"], "create")
    assert len(saved) == 1 and saved[0].operator
    assert saved[0].business_source["version_id"] == version["id"]
    assert saved[0].business_source["sha256"] == evidence["sha256"]
    uploaded_again, _ = upload(client, version, content=original)
    assert uploaded_again["id"] == evidence["id"]
    assert len(_logs(db, "report_evidence", evidence["id"], "create")) == 1

    body = review_body(version, evidence, values=[{
        "statement":"income_statement","line_no":14,"column":"period_amount",
        "amount":"0.012345","unit":"万元","source":"合成原件第1页"}])
    review = _ok(client.post("/api/report-versions/evidence/review", json=body, headers=headers()))
    assert review["revision"] == 1
    changes = _logs(db, "report_evidence", evidence["id"], "update")
    assert len(changes) == 1 and changes[0].operator
    assert changes[0].business_source["version_id"] == version["id"]
    assert changes[0].business_source["revision"] == 1
    assert changes[0].business_source["review_id"] == review["review_id"]
    assert client.post("/api/report-versions/evidence/review", json=body,
                       headers=headers()).status_code == 409
    assert len(_logs(db, "report_evidence", evidence["id"], "update")) == 1


def test_recurring_decision_and_unlink_have_actual_contract_audit(client, db):
    plan = _ok(client.post("/api/recurring-expense-plans", headers=headers(), json={
        "category":"水电","functional_category":"管理费用",
        "period_start":"2026-06","period_end":"2026-07",
        "amount_kind":"confirmed","amount":"120.00","fact_source":"合成周期依据",
        "request_id":uniq("plan"),
    }))
    plan_id = plan["id"]

    _ok(client.post("/api/recurring-expense-plans/periods", headers=headers(), json={
        "plan_id":plan_id,"period":"2026-06","state":"not_applicable","notes":"合成当月停用",
    }))
    marks = _logs(db, "recurring_expense_plan_period", plan_id)
    assert len(marks) == 1 and marks[0].operation == "update" and marks[0].operator
    assert "2026-06" in marks[0].detail and "合成当月停用" in marks[0].detail

    expense = _ok(client.post("/api/expenses", headers=headers(), json={
        "category":"水电","functional_category":"管理费用","amount":"120.00",
        "expense_date":"2026-07-10","payment_method":"company","payment_status":"unpaid",
        "description":"合成周期费用","request_id":uniq("expense"),
    }))
    expense_id = get_entity_id(expense)
    assert expense_id
    _ok(client.post("/api/recurring-expense-plans/links", headers=headers(), json={
        "plan_id":plan_id,"expense_id":expense_id,"items":[{"period":"2026-07","amount":"120.00"}],
        "notes":"合成真实关联","request_id":uniq("link"),
    }))
    reported = _logs(db, "recurring_expense_plan_period", plan_id)
    assert len(reported) == 2
    body = {"plan_id":plan_id,"period":"2026-07","notes":"合成撤销关联"}
    _ok(client.post("/api/recurring-expense-plans/links/cancel", headers=headers(), json=body))
    changes = _logs(db, "recurring_expense_plan_period", plan_id)
    assert len(changes) == 3 and changes[-1].operation == "update" and changes[-1].operator
    assert "2026-07" in changes[-1].detail and "合成撤销关联" in changes[-1].detail
    assert str(expense_id) in changes[-1].detail
    assert _ok(client.post("/api/recurring-expense-plans/links/cancel",
                           headers=headers(), json=body))["already_cancelled"]
    assert len(_logs(db, "recurring_expense_plan_period", plan_id)) == 3
