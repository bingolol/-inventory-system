"""Actual HTTP reports must not read cross-ledger journal rows as local evidence.

Every business fact is posted through the normal authenticated endpoint.
Only the integration helper imports independently copied synthetic legacy
history; original posted vouchers and installed guards are never edited.
"""

import logging
from decimal import Decimal

import pytest

import models
from database import Base
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from models_reporting import ReportSourceLink, ReportVersion
from tests.helpers import get_entity_id

logger = logging.getLogger(__name__)

D = Decimal
ANCHOR = "quarterly:2026-01-01:2026-03-31"
DATE = "2026-03-31"
AUDIT_TABLES = {"operation_logs", "audit_logs"}


def _snapshot(engine, omit=()):
    with engine.connect() as conn:
        return {table.name: sorted(map(repr, conn.execute(table.select()).all()))
                for table in Base.metadata.sorted_tables if table.name not in omit}


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _scope(client, account_id=1):
    book = next(row for row in _ok(client.get("/api/accounts")) if row["id"] == account_id)
    assert book["ledger_uid"] and book["membership_generation"] == "workspace_admin"
    return {"X-Account-ID": str(account_id), "X-Ledger-UID": book["ledger_uid"],
            "X-Ledger-Revision": str(book["lifecycle_revision"]),
            "X-Ledger-Grant": book["membership_generation"]}


def _another_book(client, current, suffix):
    identity = get_entity_id(_ok(client.post("/api/accounts", headers=current, json={
        "name": f"合成报表凭证归属核验-{suffix}", "code": f"REPORT-GL-{suffix}", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "initial_effective_date": "2026-01-01"})))
    assert identity != int(current["X-Account-ID"])
    return _scope(client, identity)


def _expense(client, scope, amount):
    result = _ok(client.post("/api/expenses", headers=scope, json={
        "functional_category": "管理费用", "category": "房租", "amount": amount,
        "expense_date": "2026-03-10", "payment_method": "company",
        "description": f"合成独立原费用{amount}"}))
    return get_entity_id(result)


def _report(client, scope):
    return client.get("/api/financial-reports/cwbb-xqykjzz", headers=scope,
                      params={"report_type": "quarterly", "date": DATE})


def _trace(client, scope, version_id=None):
    path = ("/api/report-trace" if version_id is None
            else f"/api/report-versions/{version_id}/trace")
    params = {"statement": "balance_sheet", "line": "BS-33",
              "column": "end_amount"}
    if version_id is None:
        params["anchor_key"] = ANCHOR
    return client.get(path, headers=scope, params=params)


def _amount(report):
    row = next(item for item in report["balance_sheet"] if item["line_no"] == 33)
    return D(str(row["end_amount"]))


def _move_refs(trace):
    return {int(row["source_id"])
            for part in trace["components"] for row in part.get("sources", [])
            if row["source_type"] == "account_move"}


def _save(client, scope, report):
    return client.post("/api/report-versions", headers=scope, json={
        "report_type": "quarterly", "date": DATE,
        "basis_note": "独立合成原始合法固定报表",
        "expected_fingerprint": report["prepared_fingerprint"]})


def _journal(db, scope, expense_id, amount):
    db.rollback()
    selected = db.query(Ledger).filter_by(account_uid=scope["X-Ledger-UID"]).one()
    expense = db.get(models.Expense, expense_id)
    assert expense.account_id == int(scope["X-Account-ID"])
    assert expense.amount_l1 == D(amount)
    move = db.query(AccountMove).filter_by(
        ledger_id=selected.id, source_type="expense", source_id=expense_id,
        state="posted", is_reversal=False).one()
    assert sum(line.debit_l2 for line in move.line_ids) == D(amount)
    assert sum(line.credit_l2 for line in move.line_ids) == D(amount)
    # Company unpaid expense creates an actual trade payable. The BS-33
    # balance-sheet path consumes the original GL credit directly rather than
    # depending on any independent expense-category display classification.
    credit, = [line for line in move.line_ids if line.credit_l2 > 0]
    chart = db.get(LedgerAccount, credit.ledger_account_id)
    assert chart.ledger_id == selected.id and chart.code == "2202"
    return selected, move, credit


def _positive(client, scope, amount, expected_move):
    report = _ok(_report(client, scope))
    assert _amount(report) == D(amount)
    trace = _ok(_trace(client, scope))
    assert D(str(trace["amount"])) == D(amount)
    assert _move_refs(trace) == {expected_move}, trace
    return report


def _rejected(response):
    assert response.status_code == 409, {"actual_status": response.status_code,
                                        "actual_body": response.text[:2400]}
    error = response.json()["error"]
    assert error["code"] == "DATA_INTEGRITY_ERROR", error
    return error


def test_corrupt_historical_move_line_crosses_two_ledgers_not_a_normal_report(client, db):
    a = _scope(client)
    b = _another_book(client, a, "B")
    c = _another_book(client, a, "C")
    a_expense = _expense(client, a, "40.00")
    b_expense = _expense(client, b, "91.23")
    c_expense = _expense(client, c, "7.00")
    a_gl, a_move, a_credit = _journal(db, a, a_expense, "40.00")
    b_gl, b_move, b_credit = _journal(db, b, b_expense, "91.23")
    c_gl, c_move, _c_credit = _journal(db, c, c_expense, "7.00")
    assert len({a_gl.id, b_gl.id, c_gl.id}) == 3
    aid, bid, cid = a_move.id, b_move.id, c_move.id
    chosen_a_account = db.get(LedgerAccount, a_credit.ledger_account_id)
    original_b_account = db.get(LedgerAccount, b_credit.ledger_account_id)
    assert chosen_a_account.code == original_b_account.code
    wrong_chart_id, wrong_line_id = chosen_a_account.id, b_credit.id
    original_chart_id = b_credit.ledger_account_id
    db.rollback()
    a_report = _positive(client, a, "40.00", aid)
    _positive(client, b, "91.23", bid)
    _positive(client, c, "7.00", cid)
    saved = _ok(_save(client, a, a_report))
    version_id = saved["id"]
    original_version_snapshot = saved["snapshot"]
    assert _amount(original_version_snapshot) == D("40.00")
    version_key = f"balance_sheet:BS-33@v{version_id}"
    original_links = _ok(client.get("/api/report-source-links", headers=a, params={
        "target_type": "report_line", "target_key": version_key}))["items"]
    assert {int(link["source_id"]) for link in original_links
            if link["source_type"] == "account_move"} == {aid}
    frozen_trace = _ok(_trace(client, a, version_id))
    assert {int(link['source_id']) for link in frozen_trace['source_links']
            if link['source_type'] == 'account_move'} == {aid}
    assert frozen_trace['components'] == [] and frozen_trace['coverage_status'] == 'unknown'
    db.rollback()
    original_engine = db.get_bind()
    original_rows = _snapshot(original_engine)
    # Historical corruption uses two *existing* FK targets from different GLs.
    # This is imported only into a new independent test copy, never through
    # an UPDATE against a posted voucher or its installed immutable triggers.
    db.load_history((db.get(AccountMoveLine, wrong_line_id),
                     {"ledger_account_id": wrong_chart_id}))
    assert db.get_bind() is not original_engine
    assert _snapshot(original_engine) == original_rows
    with original_engine.connect() as conn:
        assert conn.execute(AccountMoveLine.__table__.select().where(
            AccountMoveLine.id == wrong_line_id)).mappings().one()["ledger_account_id"] == original_chart_id
    bad = db.get(AccountMoveLine, wrong_line_id)
    move = db.get(AccountMove, bad.move_id)
    chart = db.get(LedgerAccount, bad.ledger_account_id)
    assert move.id == bid and move.ledger_id != chart.ledger_id
    assert chart.id == wrong_chart_id and bad.credit_l2 == D("91.23")
    with db.get_bind().connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    db.rollback()
    # Re-establish the normal test identity on this isolated history engine.
    assert _scope(client) == a
    assert _scope(client, int(b["X-Account-ID"])) == b
    assert _scope(client, int(c["X-Account-ID"])) == c
    stable = _snapshot(db.get_bind())
    reads = {"chart_book_report": _report(client, a),
             "voucher_book_report": _report(client, b),
             "chart_book_trace": _trace(client, a),
             "voucher_book_trace": _trace(client, b),
             "original_version_trace": _trace(client, a, version_id)}
    observed = {"status": {name: response.status_code for name, response in reads.items()}}
    for name, response in reads.items():
        if response.status_code == 200:
            data = response.json()
            observed[name] = (str(_amount(data)) if "balance_sheet" in data
                              else {"amount": data.get("amount"), "voucher_refs": sorted(_move_refs(data))})
    logger.info('CROSS_GL_REPORT_OBSERVED %r', (observed,))
    # Current data integrity failures cannot erase or rewrite the original
    # fixed report, and cannot obstruct an unrelated valid ledger.
    _positive(client, c, "7.00", cid)
    assert _snapshot(db.get_bind()) == stable
    before_save = _snapshot(db.get_bind(), AUDIT_TABLES)
    attempted_save = _save(client, a, a_report)
    logger.info('CROSS_GL_SAVE_OBSERVED %r', ({"status": attempted_save.status_code,
          "error": attempted_save.json().get("error", {}).get("code")},))
    assert _snapshot(original_engine) == original_rows
    assert _snapshot(db.get_bind(), AUDIT_TABLES) == before_save
    db.rollback()
    assert db.query(ReportVersion).count() == 1
    assert db.get(ReportVersion, version_id).snapshot == original_version_snapshot
    assert db.query(ReportSourceLink).filter_by(target_type="report_line", target_key=version_key).count() == len(original_links)
    # Check all actual paths after running them, so a red baseline preserves
    # concrete amounts / source refs instead of stopping at the first mismatch.
    assert observed["status"] == {name: (200 if name == "original_version_trace" else 409)
                                   for name in reads}, observed
    for name, response in reads.items():
        if name == "original_version_trace":
            archived = _ok(response)
            assert archived['amount'] == '40.00'
            assert archived['components'] == [] and archived['coverage_status'] == 'unknown'
            assert {int(link['source_id']) for link in archived['source_links']
                    if link['source_type'] == 'account_move'} == {aid}
        else:
            _rejected(response)
    _rejected(attempted_save)


def test_exact_trace_line_lookup_rejects_actual_foreign_ledger_id(client, db):
    """Adapter boundary: a real posted foreign line is not a current source."""
    from services.report_trace import SnapshotFactSource, _aml_rows

    a = _scope(client)
    b = _another_book(client, a, "lookup")
    a_expense = _expense(client, a, "40.00")
    b_expense = _expense(client, b, "91.23")
    a_gl, a_move, a_credit = _journal(db, a, a_expense, "40.00")
    b_gl, b_move, b_credit = _journal(db, b, b_expense, "91.23")
    ledger_id, own, foreign = a_gl.id, a_credit.id, b_credit.id
    a_move_id, b_move_id = a_move.id, b_move.id
    a_line_ids = {line.id for line in a_move.line_ids}
    b_line_ids = {line.id for line in b_move.line_ids}
    assert a_line_ids.isdisjoint(b_line_ids)
    assert a_gl.id != b_gl.id
    db.rollback()
    original_engine = db.get_bind()
    original_rows = _snapshot(original_engine)
    # Polymorphic historical source IDs have no cross-ledger FK; a foreign
    # move with all of its own chart lines can reference the same source key.
    # That conflicting locator must not make foreign lines available here.
    db.load_history((db.get(AccountMove, b_move_id), {"source_id": a_expense}))
    assert _snapshot(original_engine) == original_rows
    assert db.get(AccountMove, b_move_id).source_id == a_expense
    db.rollback()
    assert _scope(client) == a
    stable = _snapshot(db.get_bind())
    covered = SnapshotFactSource._move_line_ids(db, "expense", [a_expense], ledger_id=ledger_id)
    assert set(covered[a_expense]) == a_line_ids
    assert set(covered[a_expense]).isdisjoint(b_line_ids)
    rows = _aml_rows(db, [own], ledger_id=ledger_id)
    assert [(line.id, move.id, account.ledger_id) for line, move, account in rows] == [
        (own, a_move_id, ledger_id)]
    with pytest.raises(BusinessError) as denied:
        _aml_rows(db, [own, foreign], ledger_id=ledger_id)
    assert denied.value.code == ErrorCode.DATA_INTEGRITY_ERROR
    db.rollback()
    assert _snapshot(db.get_bind()) == stable


def test_trace_of_existing_version_does_not_certify_historical_foreign_voucher_link(client, db):
    """An old fixed report can carry a corrupt stored link even after the GL is clean."""
    a = _scope(client)
    b = _another_book(client, a, "frozen")
    a_expense = _expense(client, a, "40.00")
    b_expense = _expense(client, b, "91.23")
    _a_gl, a_move, _a_credit = _journal(db, a, a_expense, "40.00")
    _b_gl, b_move, _b_credit = _journal(db, b, b_expense, "91.23")
    aid, bid = a_move.id, b_move.id
    db.rollback()
    report = _positive(client, a, "40.00", aid)
    saved = _ok(_save(client, a, report))
    version_id = saved["id"]
    original_version_snapshot = saved["snapshot"]
    assert _amount(original_version_snapshot) == D("40.00")
    key = f"balance_sheet:BS-33@v{version_id}"
    link = db.query(ReportSourceLink).filter_by(
        account_id=1, target_type="report_line", target_key=key,
        source_type="account_move", source_id=str(aid)).one()
    original_engine = db.get_bind()
    stable = _snapshot(original_engine)
    link_id = link.id
    db.load_history((link, {"source_id": str(bid)}))
    assert _snapshot(original_engine) == stable
    assert db.get(ReportSourceLink, link_id).source_id == str(bid)
    db.rollback()
    assert _scope(client) == a
    before = _snapshot(db.get_bind())
    # Current GL and live sources are valid, only the prior fixed source row
    # is contradictory. Do not overwrite, truncate, or recertify the old link.
    _positive(client, a, "40.00", aid)
    observed = _trace(client, a, version_id)
    logger.info('HISTORICAL_FOREIGN_VOUCHER_OBSERVED %r', (observed.status_code,))
    assert _snapshot(db.get_bind()) == before
    _rejected(observed)
    db.rollback()
    assert db.get(ReportSourceLink, link_id).source_id == str(bid)
    assert db.get(ReportVersion, version_id).snapshot == original_version_snapshot
