"""Actual authorized stock trace provenance from a legally committed synthetic purchase."""

import logging
from decimal import Decimal as D

import models
from models_finance import AccountMove, AccountMoveLine, LedgerAccountBalance
from models_reporting import ReportVersion, ReportSourceLink
from helpers import get_entity_id

logger = logging.getLogger(__name__)

Q1 = "quarterly:2026-01-01:2026-03-31"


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


def _product(client, h, label):
    return get_entity_id(_ok(client.post("/api/products", headers=h, json={
        "name": label, "sku": label, "unit": "个", "category": "合成库存核验",
        "track_inventory": True, "purchase_price": 25, "sale_price": 50,
        "initial_stock": 0, "min_stock": 0})))


def _trace(client, h, version=None, *, amount):
    path = "/api/report-trace" if version is None else f"/api/report-versions/{version}/trace"
    params = {"statement": "balance_sheet", "line": "BS-9", "column": "end_amount"}
    if version is None:
        params["anchor_key"] = Q1
    out = _ok(client.get(path, headers=h, params=params))
    assert D(str(out["amount"])) == amount, out
    return out


def _refs(trace):
    return {int(s["source_id"]) for part in trace["components"] for s in part.get("sources", [])
            if s["source_type"] == "product"}


def test_legacy_inventory_source_is_not_foreign_in_live_or_saved_chain(client, db):
    """Actual purchase -> isolated pre-GL history -> independent disputed history.
    All business writes through the real API; only the test fixture copies
    deliberately missing journal evidence and a foreign historical product ID.
    """
    h = _scope(client)
    local1 = _product(client, h, "MASTER-77E-SKU-OWN-1")
    local2 = _product(client, h, "MASTER-77E-SKU-OWN-2")
    other = get_entity_id(_ok(client.post("/api/accounts", headers=h, json={
        "name": "合成其他账套", "code": "REPORT-STOCK-OTHER", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "initial_effective_date": "2026-01-01"})))
    assert other != 1
    foreign = _product(client, _scope(client, other), "MASTER-77E-SKU-OTHER")
    assert foreign not in {local1, local2}
    vendor = get_entity_id(_ok(client.post("/api/suppliers", headers=h, json={
        "name": "合成购货原供应商", "confirm_duplicate_name": False})))
    placed = _ok(client.post("/api/purchases/no-invoice", headers=h, json={
        "supplier_id": vendor, "business_date": "2026-03-10", "purpose": "resale",
        "payment_method": "company", "payment_status": "unpaid",
        "idempotency_key": "master-77e-real-source-purchase",
        "items": [{"product_id": local1, "quantity": 2, "unit_price": "25.00"},
                  {"product_id": local2, "quantity": 1, "unit_price": "30.00"}]}))
    order_id = placed["data"]["purchase_id"]
    db.rollback()
    source = db.get(models.PurchaseOrder, order_id)
    assert source.account_id == 1 and source.status == "completed"
    assert source.total_price_l1 == D("80.00")
    assert {(x.product_id, x.quantity_l1, x.total_price_l1) for x in source.items} == {
        (local1, 2, D("50.00")), (local2, 1, D("30.00"))}
    moves = db.query(models.StockMove).filter_by(account_id=1, source_type="purchase_order", source_id=order_id).all()
    assert {(x.product_id, x.quantity_l1, x.total_cost_l2) for x in moves} == {
        (local1, D("2"), D("50.00")), (local2, D("1"), D("30.00"))}
    affected = next(x for x in moves if x.product_id == local2)
    affected_id = affected.id
    voucher = db.query(AccountMove).filter_by(source_type="purchase_order", source_id=order_id, state="posted").one()
    assert sum(x.debit_l2 for x in voucher.line_ids) == sum(x.credit_l2 for x in voucher.line_ids) == D("80.00")
    original_voucher_id = voucher.id
    codes = {x.ledger_account_id for x in voucher.line_ids}
    balances = db.query(LedgerAccountBalance).filter(LedgerAccountBalance.ledger_account_id.in_(codes)).all()
    db.rollback()
    official_live = _report(client, h, "2026-03-31")
    assert D(str(next(row["end_amount"] for row in official_live["balance_sheet"] if row["line_no"] == 9))) == D("80.00")
    # Capture a genuine immutable historical report while the legal original
    # voucher still exists. Only the separately imported later historical
    # copies lack that original journal, never the source transaction.
    historic_version = _save(client, h, "2026-03-31", report=official_live)["id"]
    historic_target = f"balance_sheet:BS-9@v{historic_version}"
    historic_links = _ok(client.get("/api/report-source-links", headers=h, params={
        "target_type": "report_line", "target_key": historic_target}))["items"]
    assert historic_links and not any(x["source_type"] == "product" for x in historic_links)
    db.rollback()
    actual_engine = db.get_bind()
    pristine = _rows(actual_engine)
    changes = [(row, None) for row in voucher.line_ids] + [(voucher, None)]
    changes.extend((row, {"balance_l4": D("0"), "debit_total_l4": D("0"), "credit_total_l4": D("0")})
                   for row in balances)
    db.load_history(*changes)
    assert db.get_bind() is not actual_engine and _rows(actual_engine) == pristine
    assert db.query(AccountMove).count() == 0 and db.query(AccountMoveLine).count() == 0
    assert db.get(models.PurchaseOrder, order_id).total_price_l1 == D("80.00")
    db.rollback()
    assert _scope(client) == h
    previous_history = db.get_bind()
    previous_rows = _rows(previous_history)
    # With a verified GL chart but missing original journal, the live official
    # report correctly retains its GL 0; distinguish the historical stock
    # components worth 80 and explicit unexplained difference -80.
    known = _trace(client, h, amount=D("0.00"))
    assert _refs(known) == {local1, local2}
    assert sum(D(str(x["amount"])) for x in known["components"]) == D("80.00")
    assert D(str(known["unexplained_balance"])) == D("-80.00")
    assert _rows(previous_history) == previous_rows
    bad_row = db.get(models.StockMove, affected_id)
    assert bad_row.product_id == local2
    db.load_history((bad_row, {"product_id": foreign}))
    assert db.get_bind() is not previous_history
    assert _rows(previous_history) == previous_rows
    assert _rows(actual_engine) == pristine
    assert db.get(models.StockMove, affected_id).account_id == 1
    assert db.get(models.StockMove, affected_id).product_id == foreign
    assert db.get(models.Product, foreign).account_id == other
    assert db.get(models.Product, local1).account_id == 1
    db.rollback()
    assert _scope(client) == h
    physical = _rows(db.get_bind())
    live = _trace(client, h, amount=D("0.00"))
    logger.info('LIVE_STOCK_SOURCE_OBSERVED %r', ({"book": 1, "foreign_book": other,
          "foreign_product": foreign, "refs": sorted(_refs(live)),
          "amount": live["amount"], "unexplained_balance": live["unexplained_balance"],
          "foreign_source": [ref for part in live["components"] for ref in part["sources"]
                             if ref["source_type"] == "product" and int(ref["source_id"]) == foreign]},))
    historic = _trace(client, h, historic_version, amount=D("80.00"))
    report = _report(client, h, "2026-03-31")
    assert _rows(db.get_bind()) == physical
    assert D(str(next(row["end_amount"] for row in report["balance_sheet"] if row["line_no"] == 9))) == D("0.00")
    version = _save(client, h, "2026-03-31", report=report)["id"]
    after_save = _rows(db.get_bind())
    allow = {"report_versions", "report_source_links", "operation_logs", "audit_logs"}
    assert {n: r for n, r in after_save.items() if n not in allow} == {
        n: r for n, r in physical.items() if n not in allow}
    target = f"balance_sheet:BS-9@v{version}"
    refs = _ok(client.get("/api/report-source-links", headers=h,
                          params={"target_type": "report_line", "target_key": target}))
    historic_now = _ok(client.get("/api/report-source-links", headers=h,
                          params={"target_type": "report_line", "target_key": historic_target}))["items"]
    fixed = _trace(client, h, version, amount=D("0.00"))
    assert _rows(db.get_bind()) == after_save
    assert historic_now == historic_links
    # Saved zero GL report deliberately doesn't persist 80 worth of stock
    # product links; don't confuse current trace's displayed claims with DB links.
    product_refs = [row for row in refs["items"] if row["source_type"] == "product"]
    assert product_refs == []
    assert D(str(live["unexplained_balance"])) == D("-80.00")
    actual = {"live_GL": live["amount"], "original_frozen_amount": historic["amount"],
              "live_component_amounts": [part["amount"] for part in live["components"]],
              "live": sorted(_refs(live)), "new_version_stored_product_links": product_refs,
              "old_version_trace": sorted(_refs(historic)),
              "new_version_trace": sorted(_refs(fixed)),
              "own": [local1, local2], "other_book": other, "foreign": foreign,
              "live_unknowns": live["unknowns"],
              "foreign_claims": [s for part in live["components"] for s in part["sources"]
                                 if s["source_type"] == "product" and int(s["source_id"]) == foreign]}
    logger.info('STOCK_SOURCE_OBSERVED %r', (actual,))
    assert _refs(live) == {local1}, actual
    assert historic['components'] == fixed['components'] == []
    assert historic['coverage_status'] == fixed['coverage_status'] == 'unknown'
    assert historic['source_links'] and fixed['source_links'] == []
    assert {int(row['source_id']) for row in historic['source_links']
            if row['source_type'] == 'account_move'} == {original_voucher_id}
    gap = next(item for item in live["components"] if D(str(item["amount"])) == D("30.00"))
    assert gap["sources"] == [] and gap["source_gap"]["code"] == "unresolvable_source"
    assert any(row["code"] == "unresolvable_source" for row in live["unknowns"])
    assert any(row["code"] == "historical_components_unavailable" for row in fixed["unknowns"])
    assert db.query(AccountMove).count() == 0 and db.query(ReportVersion).count() == 2
    assert not db.query(ReportSourceLink).filter_by(
        account_id=1, target_type="report_line", target_key=target,
        source_type="product", source_id=str(foreign)).count()
