"""Real HTTP/stdio regressions: no explicit business fact may silently disappear."""
import asyncio
import json
from copy import deepcopy
from decimal import Decimal as D

import pytest

import models
from models_facts import PendingNoInvoiceAttempt
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance
from tests.integration.audit_transport_context import fresh
from tests.integration.test_mcp_no_invoice_first_payment_state import voucher
from tests.integration.test_no_invoice_persistent_attempts import _setup

pytestmark = pytest.mark.integration


def snapshot(db):
    """Inspect stored rows, not the endpoint's own description of its effects."""
    db.expire_all()
    tables = (
        models.PurchaseOrder, models.PurchaseItem, models.SaleOrder, models.SaleItem,
        models.Inventory, models.StockMove, models.PersonalAdvance, models.Payment,
        models.Receipt, models.BankAccount, models.BankTransaction, models.CashFlowTransaction,
        models.Invoice, AccountMove, AccountMoveLine, AccountPartialReconcile,
        LedgerAccountBalance, PendingNoInvoiceAttempt,
    )
    return tuple(tuple(tuple(row) for row in db.execute(
        model.__table__.select().order_by(*model.__table__.primary_key.columns)
    )) for model in tables)


def assert_http_rejected(response):
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR", response.text


def assert_mcp_rejected(reply):
    assert reply.get("ok") is False and "confirm_token" not in reply, reply
    assert reply["error"]["code"] == "VALIDATION_ERROR", reply


def paths(entry):
    direct = f"/api/{entry}/no-invoice"
    return direct, direct + "/attempt", f"/api/business-attempts/{'sale' if entry == 'sales' else 'purchase'}"


def advance_conflicts(body):
    for fields in (
        {"advancer_name": "虚构实际垫付人"},
        {"advance_date": "2026-06-11"},
        {"advancer_name": "虚构实际垫付人", "advance_date": "2026-06-11"},
        {"advancer_name": ""},  # preserve the original command's non-null rule
    ):
        yield {**body, **fields}


def invoice_conflicts(body):
    for fields in (
        {"invoice_no": "FICTITIOUS-REAL-FACE-01"},
        {"tax_amount": "3.00"},
    ):
        yield {**body, **fields}
    for fields in (
        {"tax_rate": "0.03"},
        {"tax_amount": "3.00"},
        {"amount_with_tax": "177.50"},
    ):
        yield {**body, "items": [{**body["items"][0], **fields}]}


def test_company_cannot_discard_explicit_advance_facts_at_either_attempt_route(client, db, fresh_tables):
    _, headers, body = _setup(client, db, "purchases")
    before = snapshot(db)
    for request in advance_conflicts(body):
        for endpoint in paths("purchases"):
            assert_http_rejected(client.post(endpoint, headers=headers, json=request))
            assert snapshot(db) == before
    assert client.get(paths("purchases")[1], headers=headers).json()["attempt"] is None


@pytest.mark.parametrize("entry", ["sales", "purchases"])
def test_no_invoice_cannot_ignore_explicit_face_or_line_tax_facts(client, db, fresh_tables, entry):
    _, headers, body = _setup(client, db, entry)
    before = snapshot(db)
    for request in invoice_conflicts(body):
        for endpoint in paths(entry):
            assert_http_rejected(client.post(endpoint, headers=headers, json=request))
            assert snapshot(db) == before


@pytest.mark.parametrize("entry", ["sales", "purchases"])
def test_correct_attempt_and_replay_preserve_cash_stock_tax_and_original_receipt(client, db, fresh_tables, entry):
    account, headers, body = _setup(client, db, entry)
    purchase = entry == "purchases"
    direct, reserve, generic = paths(entry)
    before = snapshot(db)
    request = {**body, "advancer_name": None, "advance_date": None} if purchase else body
    first = client.post(reserve, headers=headers, json=request)
    assert first.status_code == 200, first.text
    attempt = first.json()["attempt"]
    pending = db.get(PendingNoInvoiceAttempt, attempt["attempt_id"])
    key, digest, raw = pending.request_key, pending.request_fingerprint, pending.request_json
    # Explicitly absent advance facts must not become a name/date on either
    # business kind. The original request retains its actual counterparty.
    request_facts = json.loads(raw)
    assert "advancer_name" not in request_facts and "advance_date" not in request_facts
    partner_field = "supplier_id" if purchase else "customer_id"
    assert request_facts[partner_field] == body[partner_field]
    assert snapshot(db)[:-1] == before[:-1]
    for endpoint in (reserve, generic):
        existing = client.post(endpoint, headers=headers, json=body)
        assert existing.status_code == 200 and existing.json()["replay"], existing.text
        assert existing.json()["attempt"]["attempt_id"] == attempt["attempt_id"]
    pending_snapshot = snapshot(db)
    conflicts = list(invoice_conflicts(body)) + (list(advance_conflicts(body)) if purchase else [])
    for endpoint in (reserve, generic):
        for bad in conflicts:
            assert_http_rejected(client.post(endpoint, headers=headers, json=bad))
            assert snapshot(db) == pending_snapshot
    assert (pending.request_key, pending.request_fingerprint, pending.request_json) == (key, digest, raw)

    path = reserve + "/" + attempt["attempt_id"] + "/execute"
    executed = client.post(path, headers=headers)
    assert executed.status_code == 200, executed.text
    result = executed.json()["attempt"]["receipt"]
    order_id = result["order_id"]
    model = models.PurchaseOrder if purchase else models.SaleOrder
    source = "purchase_order" if purchase else "sale_order"
    order = db.get(model, order_id)
    assert order.account_id == account.id and order.source_type == "no_invoice"
    assert order.total_price_l1 == D("174.50") and order.payment_status == "unpaid"
    assert db.query(AccountMove).count() == 1
    if purchase:
        assert order.tax_amount_l1 == D(0)
        assert voucher(db, source, order_id) == [("1405", D("174.50"), D(0)), ("2202", D(0), D("174.50"))]
        stock = db.query(models.Inventory).filter_by(account_id=account.id, product_id=body["items"][0]["product_id"]).one()
        assert stock.quantity_l4 == 1 and stock.total_value_l4 == D("174.50")
        assert db.query(models.StockMove).filter_by(account_id=account.id).count() == 1
    else:
        assert order.tax_amount_l1 == D("1.73")
        assert voucher(db, source, order_id) == [
            ("1122", D("174.50"), D(0)), ("222103", D(0), D("1.73")), ("6001", D(0), D("172.77")),
        ]
    assert db.query(models.Invoice).count() == db.query(models.PersonalAdvance).count() == 0
    assert db.query(models.BankTransaction).count() == db.query(models.Payment).count() == db.query(models.Receipt).count() == 0

    frozen = snapshot(db)
    for endpoint in (reserve, generic):
        for bad in conflicts:
            assert_http_rejected(client.post(endpoint, headers=headers, json=bad))
            assert snapshot(db) == frozen
        replay = client.post(endpoint, headers=headers, json=body)
        assert replay.status_code == 200 and replay.json()["replay"], replay.text
        assert replay.json()["attempt"]["receipt"] == result
    for bad in conflicts:
        assert_http_rejected(client.post(direct, headers=headers, json={**bad, "idempotency_key": key}))
        assert snapshot(db) == frozen
    same = client.post(direct, headers=headers, json={**request, "idempotency_key": key})
    assert same.status_code == 200 and same.json()["data"]["idempotent_replay"], same.text
    assert same.json()["data"]["original_receipt"]["order_id"] == order_id
    reapplied = client.post(path, headers=headers)
    assert reapplied.status_code == 200 and reapplied.json()["replay"], reapplied.text
    assert reapplied.json()["attempt"]["receipt"] == result
    assert snapshot(db) == frozen


def test_actual_private_advance_purchase_is_preserved_not_projected_as_company(client, db, fresh_tables):
    account, headers, body = _setup(client, db, "purchases")
    direct, reserve, _ = paths("purchases")
    request = {**body, "payment_method": "private_advance", "payment_status": "paid",
               "advancer_name": "虚构实际垫付人", "advance_date": "2026-06-11"}
    prepared = client.post(reserve, headers=headers, json=request)
    assert prepared.status_code == 200, prepared.text
    attempt = prepared.json()["attempt"]
    assert attempt["review"]["advancer_name"] == request["advancer_name"]
    assert attempt["review"]["advance_date"] == request["advance_date"]
    row = db.get(PendingNoInvoiceAttempt, attempt["attempt_id"])
    key = row.request_key
    executed = client.post(reserve + "/" + attempt["attempt_id"] + "/execute", headers=headers)
    assert executed.status_code == 200, executed.text
    order_id = executed.json()["attempt"]["receipt"]["order_id"]
    advance = db.query(models.PersonalAdvance).filter_by(account_id=account.id).one()
    assert advance.advancer_name == request["advancer_name"]
    assert advance.advance_date_l1.date().isoformat() == request["advance_date"]
    assert advance.settled_entity_type == "purchase_order" and advance.settled_entity_id == order_id
    # Linked purchase derives the exact amount, never fabricates a second entered amount.
    assert advance.amount_l1 is None and advance.amount_l2 == D("174.50")
    assert advance.amount == D("174.50") and advance.remaining_amount == D("174.50")
    assert voucher(db, "purchase_order", order_id) == [("1405", D("174.50"), D(0)), ("2241", D(0), D("174.50"))]
    assert db.query(models.BankTransaction).count() == db.query(models.Payment).count() == db.query(models.Invoice).count() == 0
    frozen = snapshot(db)
    retry = client.post(direct, headers=headers, json={**request, "idempotency_key": key})
    assert retry.status_code == 200 and retry.json()["data"]["idempotent_replay"], retry.text
    assert retry.json()["data"]["original_receipt"]["personal_advance"]["advance_id"] == advance.id
    assert snapshot(db) == frozen


def test_real_mcp_preview_and_write_share_strict_fact_schema(client, db, fresh_tables, tmp_path):
    _, headers, sale = _setup(client, db, "sales")
    _, _, purchase = _setup(client, db, "purchases")
    initial = snapshot(db)

    async def run():
        async with fresh(db, tmp_path) as call:
            for name, body in (("create_no_invoice_purchase", purchase), ("create_no_invoice_sale", sale)):
                is_purchase = name.endswith("purchase")
                conflicts = list(invoice_conflicts(body))
                if is_purchase:
                    conflicts += list(advance_conflicts(body))
                for invalid in conflicts:
                    for dry_run in (True, False):
                        assert_mcp_rejected(await call(name, {**invalid, "dry_run": dry_run}))
                        assert snapshot(db) == initial
            for path, body in (("create_no_invoice_purchase", purchase), ("create_no_invoice_sale", sale)):
                # For valid preview/durable posting, the MCP envelope remains separate from the model.
                current = snapshot(db)
                peek = await call(path, {**body, "dry_run": True})
                assert peek["ok"] and peek["dry_run"], peek
                assert snapshot(db) == current
                first = await call(path, deepcopy(body))
                assert first["ok"] and not first["result"]["data"]["idempotent_replay"], first
                posted = snapshot(db)
                replay = await call(path, deepcopy(body))
                assert replay["ok"] and replay["result"]["data"]["idempotent_replay"], replay
                assert replay["result"]["entity_id"] == first["result"]["entity_id"]
                assert snapshot(db) == posted
                invalid = list(invoice_conflicts(body))[-1]
                if path.endswith("purchase"):
                    invalid = {**body, "advancer_name": "虚构实际垫付人"}
                for dry_run in (True, False):
                    assert_mcp_rejected(await call(path, {**invalid, "dry_run": dry_run}))
                    assert snapshot(db) == posted

    asyncio.run(run())
    assert db.query(models.PurchaseOrder).count() == db.query(models.SaleOrder).count() == 1
    assert db.query(AccountMove).count() == 2 and db.query(models.StockMove).count() == 1
    assert db.query(models.PersonalAdvance).count() == db.query(models.Invoice).count() == 0
    assert client.get("/api/confirm/pending", headers=headers).json()["pending"] == []
