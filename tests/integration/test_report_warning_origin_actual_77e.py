"""Actual isolated HTTP report warning identity and export controls."""

import logging
from decimal import Decimal as D

from models_reporting import ReportWarning
from tests.fixtures.report_xls_template import build_template

logger = logging.getLogger(__name__)

Q3 = "quarterly:2026-07-01:2026-09-30"


def _rows(engine, omit=()):
    from database import Base
    with engine.connect() as conn:
        return {table.name: sorted(map(repr, conn.execute(table.select()).all()))
                for table in Base.metadata.sorted_tables if table.name not in omit}


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _scope(client, account_id=1):
    records = _ok(client.get("/api/accounts"))
    book = next(item for item in records if item["id"] == account_id)
    assert book["ledger_uid"] and book["membership_generation"] == "workspace_admin", book
    return {"X-Account-ID": str(account_id), "X-Ledger-UID": book["ledger_uid"],
            "X-Ledger-Revision": str(book["lifecycle_revision"]),
            "X-Ledger-Grant": book["membership_generation"]}


def _report(client, h, date):
    return _ok(client.get("/api/financial-reports/cwbb-xqykjzz", headers=h,
                          params={"report_type": "quarterly", "date": date}))


def _save(client, h, date, report=None):
    if report is None:
        report = _report(client, h, date)
    return _ok(client.post("/api/report-versions", headers=h, json={
        "report_type": "quarterly", "date": date, "basis_note": "独立合成真实属期",
        "expected_fingerprint": report["prepared_fingerprint"]}))


def _preview(client, h):
    return _ok(client.post("/api/export/cwbb-xqykjzz/preview", headers=h,
        data={"report_type": "quarterly", "date": "2026-09-30"},
        files={"template": ("合成报表模板.xls", build_template())}))


def _export(client, h, fingerprint):
    return client.post("/api/export/cwbb-xqykjzz", headers=h,
        data={"report_type": "quarterly", "date": "2026-09-30",
              "expected_fingerprint": fingerprint},
        files={"template": ("合成报表模板.xls", build_template())})


def _refresh(client, h):
    return _ok(client.post("/api/report-precheck/refresh", headers=h,
                           json={"anchor_key": Q3}))


def test_manual_internal_label_cannot_imply_system_clearance(client, db):
    h = _scope(client)
    _save(client, h, "2025-12-31")
    _save(client, h, "2026-06-30")
    before = _rows(db.get_bind())
    base = _preview(client, h)
    assert base["ready"] is True, base["gate"]
    assert _export(client, h, base["fingerprint"]).status_code == 200
    initial = _rows(db.get_bind())
    assert initial == before
    entered = _ok(client.post("/api/report-warnings", headers=h, json={
        "source": "internal_check", "report_type": "quarterly",
        "period_start": "2026-07-01", "period_end": "2026-09-30", "anchor_key": Q3,
        "item": {"row_code": "IS-14", "column_code": "cumulative_amount",
                 "field_label": "管理费用", "current_value": "20.00",
                 "expected_value": "19.00", "unit": "元", "category": "must_fix",
                 "source_text": "人工录入真实待核差额，非系统检查身份"}}))
    wanted = entered["created"][0]
    db.rollback()
    row = db.get(ReportWarning, wanted)
    assert row.source == "internal_check" and not row.check_code and row.status == "open"
    assert row.current_value - row.expected_value == D("1.00")
    db.rollback()
    before_blocker = _rows(db.get_bind())
    view = _preview(client, h)
    response = _export(client, h, view["fingerprint"])
    assert _rows(db.get_bind()) == before_blocker
    observed = {"warning_id": wanted, "ready": view["ready"],
                "export_status": response.status_code, "gate": view["gate"]}
    logger.info('MANUAL_WARNING_OBSERVED %r', (observed,))
    assert view["ready"] is False and response.status_code == 422, observed
    assert response.json()["error"]["code"] == "REPORT_NOT_READY"
    assert any(item.get("warning_id") == wanted and item["status"] == "open"
               for item in view["gate"]["blockers"])
    listed = _ok(client.get("/api/report-warnings", headers=h, params={"anchor_key": Q3}))
    item = next(entry for entry in listed["items"] if entry["id"] == wanted)
    for decision in ("resolve", "waive"):
        allowed_audit = {"operation_logs", "audit_logs"}
        rejection_before = _rows(db.get_bind(), allowed_audit)
        refused = client.post(f"/api/report-warnings/{wanted}/decision", headers=h, json={
            "warning_id": wanted, "expected_revision": item["decision_revision"],
            "expected_fingerprint": item["fingerprint"], "decision": decision,
            "reason": "原差额仍为一元，不得伪作销案"})
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "REPORT_CONTRACT_INVALID"
        assert _rows(db.get_bind(), allowed_audit) == rejection_before
    omitted = {"report_warnings", "operation_logs", "audit_logs"}
    stable = _rows(db.get_bind(), omitted)
    _refresh(client, h)
    assert _rows(db.get_bind(), omitted) == stable
    db.rollback()
    assert db.get(ReportWarning, wanted).status == "open"
    db.rollback()
    assert _preview(client, h)["ready"] is False


def test_genuine_same_scope_check_clears_on_real_value_match(client, db):
    h = _scope(client)
    _save(client, h, "2025-12-31")
    _save(client, h, "2026-03-31")
    _ok(client.post("/api/expenses", headers=h, json={
        "functional_category": "管理费用", "category": "房租", "amount": "100.00",
        "expense_date": "2026-05-10", "payment_method": "company",
        "payment_status": "unpaid"}))
    omitted = {"report_versions", "report_source_links", "report_warnings", "operation_logs", "audit_logs"}
    stable = _rows(db.get_bind(), omitted)
    first = _refresh(client, h)
    pending = next(item for item in first["checks"] if item["check_code"] == "cumulative_bridge"
                   and item["line_code"] == "IS-14")
    assert pending["difference"] == "100.00" and pending["level"] == "must_fix", pending
    key = pending["warning_id"]
    db.rollback()
    assert db.get(ReportWarning, key).check_code == "cumulative_bridge"
    assert db.get(ReportWarning, key).status == "open"
    db.rollback()
    assert any(item.get("warning_id") == key for item in _preview(client, h)["gate"]["blockers"])
    _save(client, h, "2026-06-30")
    actual = next(item for item in _refresh(client, h)["checks"]
                  if item["check_code"] == "cumulative_bridge" and item["line_code"] == "IS-14")
    assert actual["difference"] == "0.00" and actual["level"] == "passed", actual
    db.rollback()
    assert db.get(ReportWarning, key).status == "resolved"
    db.rollback()
    assert not any(item.get("warning_id") == key for item in _preview(client, h)["gate"]["blockers"])
    assert _rows(db.get_bind(), omitted) == stable
    logger.info('SYSTEM_WARNING_OBSERVED %r', ({"before": "100.00", "after": "0.00", "status": "resolved"},))



def test_legacy_warning_check_code_without_matching_internal_identity_still_blocks(client, db):
    """A known historical code is not proof the warning came from that system check."""
    from services.report_contract import internal_warning_fingerprint

    h = _scope(client)
    _save(client, h, "2025-12-31")
    _save(client, h, "2026-06-30")
    entered = _ok(client.post("/api/report-warnings", headers=h, json={
        "source": "internal_check", "report_type": "quarterly",
        "period_start": "2026-07-01", "period_end": "2026-09-30", "anchor_key": Q3,
        "item": {"row_code": "IS-14", "column_code": "cumulative_amount",
                 "field_label": "管理费用", "current_value": "20.00",
                 "expected_value": "19.00", "unit": "元", "category": "must_fix",
                 "source_text": "合成历史人工警告"}}))
    key = entered["created"][0]
    row = db.get(ReportWarning, key)
    actual = internal_warning_fingerprint(1, Q3, "quarterly", "IS-14",
                                          "cumulative_amount", "cumulative_bridge")
    assert not row.check_code and row.fingerprint != actual
    original_engine = db.get_bind()
    original_rows = _rows(original_engine)
    db.load_history((row, {"check_code": "cumulative_bridge"}))
    assert db.get_bind() is not original_engine
    assert _rows(original_engine) == original_rows
    restored = db.get(ReportWarning, key)
    assert restored.fingerprint != actual and restored.check_code == "cumulative_bridge"
    db.rollback()
    assert _scope(client) == h
    stable = _rows(db.get_bind())
    view = _preview(client, h)
    exported = _export(client, h, view["fingerprint"])
    assert view["ready"] is False and exported.status_code == 422, view
    assert exported.json()["error"]["code"] == "REPORT_NOT_READY"
    assert _rows(db.get_bind()) == stable
    _refresh(client, h)
    db.rollback()
    assert db.get(ReportWarning, key).status == "open"
    assert db.get(ReportWarning, key).fingerprint != actual
