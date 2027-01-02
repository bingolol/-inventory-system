"""税收滞纳金报表明细：个人垫付入口、第 24/29 行与下钻来源。"""
from datetime import date
from decimal import Decimal
from collections import Counter

import models
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.integration.test_bank_source_convergence import _snap

HEADERS = make_headers(operator="user", account_id=get_account_id())


def _manual_move(db, lines, move_date=date(2026, 6, 26), source_type=None,
                 is_reversal=False, reversed_entry_id=None):
    account = db.query(models.Account).filter(models.Account.id == get_account_id()).one()
    ledger = db.query(Ledger).filter(Ledger.code == account.code).one()
    move = AccountMove(ledger_id=ledger.id, name="手工测试凭证", move_type="manual",
                       date_l1=move_date, state="draft", source_type=source_type,
                       is_reversal=is_reversal, reversed_entry_id=reversed_entry_id)
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        la = db.query(LedgerAccount).filter(
            LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == code).one()
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=la.id,
                               debit_l2=Decimal(debit), credit_l2=Decimal(credit)))
    db.flush()
    move.state = "posted"
    db.commit()
    return move


def _report(client, date_str="2026-09-30"):
    response = client.get("/api/financial-reports/cwbb-xqykjzz",
                          params={"report_type": "quarterly", "date": date_str},
                          headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _row(report, statement, line_no):
    return next(row for row in report[statement] if row["line_no"] == line_no)


def _create_advance(client, **overrides):
    payload = {
        "advancer_name": "虚构垫付人",
        "amount": "3.98",
        "advance_date": "2026-06-26",
        "debit_account_code": "6711",
        "business_nature": "tax_late_fee",
        "description": "Q1所得税滞纳金（缴款书TEST-001）",
    }
    payload.update(overrides)
    return client.post("/api/personal-advances", json=payload, headers=HEADERS)


def test_personal_advance_late_fee_feeds_line_29_and_trace(client):
    created = _create_advance(client)
    assert created.status_code == 200, created.text
    advance_no = created.json()["data"]["advance_no"]

    report = _report(client)
    row24 = _row(report, "income_statement", 24)
    row29 = _row(report, "income_statement", 29)
    assert row24["period_amount"] == 0.0
    assert row24["cumulative_amount"] == 3.98
    assert row29["period_amount"] == 0.0
    assert row29["cumulative_amount"] == 3.98
    assert row29["cumulative_status"] == "known"

    anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"
    trace = client.get("/api/report-trace", params={
        "anchor_key": anchor, "statement": "income_statement",
        "line": "IS-29", "column": "cumulative_amount",
    }, headers=HEADERS)
    assert trace.status_code == 200, trace.text
    body = trace.json()
    assert Decimal(body["amount"]) == Decimal("3.98")
    assert body["components"]
    assert any(advance_no in (source.get("note") or "")
               for component in body["components"]
               for source in component["sources"])

    trace24 = client.get("/api/report-trace", params={
        "anchor_key": anchor, "statement": "income_statement",
        "line": "IS-24", "column": "cumulative_amount",
    }, headers=HEADERS).json()
    assert Decimal(trace24["amount"]) == Decimal("3.98")
    assert trace24["components"]


def test_reversed_late_fee_keeps_zero_but_traceable(client, db):
    created = _create_advance(client, advance_date="2026-09-10")
    assert created.status_code == 200, created.text
    advance_id = created.json()["data"]["id"]
    advance = db.get(models.PersonalAdvance, advance_id)
    original = db.query(AccountMove).filter_by(
        source_type="personal_advance", source_id=advance_id, state="posted", is_reversal=False,
    ).one()
    original_id, ledger_id = original.id, original.ledger_id
    original_date = date(2026, 9, 10)
    assert advance.advance_date_l1.date() == original.date_l1 == original_date
    assert advance.settled_entity_id is None and not advance.is_reversed
    original_lines = Counter((line.ledger_account_id, line.debit_l2, line.credit_l2)
                             for line in original.line_ids)
    assert original_lines
    bank_count = db.query(models.BankTransaction).count()
    reversed_response = client.post(f"/api/personal-advances/{advance_id}/reverse",
                                    headers=HEADERS)
    assert reversed_response.status_code == 200, reversed_response.text
    result = reversed_response.json()
    assert result["success"] and result["data"]["is_reversed"]
    assert result["entity_id"] == advance_id
    db.expire_all()
    reloaded = db.get(models.PersonalAdvance, advance_id)
    reversal = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type="personal_advance", source_id=advance_id,
        state="posted", is_reversal=True,
    ).one()
    assert reloaded.is_reversed and reloaded.reversed_at is not None and reloaded.amount_l1 == Decimal("3.98")
    assert db.get(AccountMove, original_id).state == "posted"
    assert reversal.id == result["changes"]["reversal_voucher_id"]
    assert reversal.reversed_entry_id == original_id and reversal.date_l1 == original_date
    assert Counter((line.ledger_account_id, line.debit_l2, line.credit_l2) for line in reversal.line_ids) == Counter({
        (account, credit, debit): count for (account, debit, credit), count in original_lines.items()
    })
    assert db.query(models.BankTransaction).count() == bank_count
    before_repeat = _snap(db)
    repeat = client.post(f"/api/personal-advances/{advance_id}/reverse", headers=HEADERS)
    assert repeat.status_code == 422, repeat.text
    assert repeat.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _snap(db) == before_repeat

    report = _report(client)
    row24 = _row(report, "income_statement", 24)
    row29 = _row(report, "income_statement", 29)
    assert row24["cumulative_amount"] == 0.0
    assert row29["cumulative_amount"] == 0.0
    assert row29["cumulative_status"] == "known"

    anchor = f"{report['report_type']}:{report['period_start']}:{report['period_end']}"
    for line in ("IS-24", "IS-29"):
        trace = client.get("/api/report-trace", params={
            "anchor_key": anchor, "statement": "income_statement",
            "line": line, "column": "cumulative_amount",
        }, headers=HEADERS).json()
        assert Decimal(trace["amount"]) == Decimal("0")
        assert trace["components"], trace
        assert any(source.get("source_type") == "account_move"
                   for component in trace["components"]
                   for source in component["sources"])

    late_fee_trace = client.get("/api/report-trace", params={
        "anchor_key": anchor, "statement": "income_statement",
        "line": "IS-29", "column": "cumulative_amount",
    }, headers=HEADERS).json()
    assert any(source.get("note", "").startswith("PA-")
               for component in late_fee_trace["components"]
               for source in component["sources"] if source.get("source_type") == "personal_advance")


def test_6711_requires_explicit_tax_late_fee_nature(client):
    missing = _create_advance(client, business_nature=None)
    assert missing.status_code in (400, 422), missing.text
    assert "税收滞纳金" in missing.text

    missing_description = _create_advance(client, description="")
    assert missing_description.status_code in (400, 422), missing_description.text
    assert "说明" in missing_description.text


def test_unclassified_6701_voucher_keeps_line_29_pending(client, db):
    _manual_move(db, [("6701", "3.98", "0"), ("2241", "0", "3.98")],
                 move_date=date(2026, 6, 26), source_type=None)

    report = _report(client)
    row24 = _row(report, "income_statement", 24)
    row29 = _row(report, "income_statement", 29)
    assert row24["cumulative_amount"] == 3.98
    assert row29["cumulative_amount"] is None
    assert row29["cumulative_status"] == "pending"
    assert any(issue["code"] == "income_detail_classification_missing"
               for issue in report["precheck"]["issues"])


def test_unclassified_net_zero_still_keeps_line_29_pending(client, db):
    original = _manual_move(db, [("6711", "3.98", "0"), ("2241", "0", "3.98")],
                            move_date=date(2026, 6, 26), source_type=None)
    _manual_move(db, [("6711", "0", "3.98"), ("2241", "3.98", "0")],
                 move_date=date(2026, 6, 26), source_type=None,
                 is_reversal=True, reversed_entry_id=original.id)

    report = _report(client)
    row24 = _row(report, "income_statement", 24)
    row29 = _row(report, "income_statement", 29)
    assert row24["cumulative_amount"] == 0.0
    assert row29["cumulative_amount"] is None
    assert row29["cumulative_status"] == "pending"
