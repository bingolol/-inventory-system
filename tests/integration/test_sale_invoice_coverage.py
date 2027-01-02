"""真实销项蓝票原单容量：已有足额、无票补票、分票税额及实际只读助手回查。"""
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from copy import deepcopy
from decimal import Decimal

import pytest

from helpers import get_account_id
from models import Invoice, SaleOrder
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp  # noqa: F401
from tests.integration.test_invoice_to_sale_order import (
    _base_out_invoice_payload, _business_rows, _except_new_invoice_evidence,
    _h, _invoice, _next_inv_no, _post, _posted_voucher, _sale_order,
)
from tests.integration.test_mcp_protocol_layer import _call, _payload, _select_book

pytestmark = pytest.mark.integration
LOG = logging.getLogger(__name__)


def _tax(client, db):
    before = _business_rows(db)
    response = client.get("/api/tax-report?year=2026&quarter=2", headers=_h())
    assert response.status_code == 200, response.text
    result = response.json()
    assert _business_rows(db) == before
    return (Decimal(str(result["output_total"])), Decimal(str(result["output_tax_l1"])),
            result["invoice_summary"]["out_count"])


def _link(payload, order_id, *, quantity, rate):
    result = deepcopy(payload)
    net = Decimal(quantity) * Decimal(result["items"][0]["unit_price"])
    tax = net * rate
    result.update(invoice_no=_next_inv_no(), sale_order_action="link_existing",
                  related_order_id=order_id, related_order_type="sale_order",
                  amount_with_tax=str(net + tax), tax_amount=str(tax), tax_rate=str(rate))
    result["items"][0].update(quantity=quantity, tax_rate=str(rate), tax_amount=str(tax),
                              amount_with_tax=str(net + tax))
    return result


def _sdk_sale(order_id, db):
    before = _business_rows(db)
    result = _call("get_sale_order", {"order_id": order_id})
    assert result.isError is False, result
    data = _payload(result)
    assert data["ok"] is True and data["order"]["id"] == order_id
    assert _business_rows(db) == before
    return data


def test_second_full_blue_invoice_rejected_without_repost_or_tax_duplication(client, db, authenticated_cash_mcp):
    from mcp_server import tools

    aid = get_account_id()
    _select_book(tools, aid)
    payload = _base_out_invoice_payload(client)
    payload["invoice_type"] = "special"  # 3%放弃减税明确使用专票。
    first = _post(client, payload)
    assert first.status_code == 200, first.text
    invoice = _invoice(db, aid, payload)
    order = _sale_order(db, aid, invoice, payload)
    order_id = order.id
    original = _business_rows(db)
    financial = _except_new_invoice_evidence(db)
    voucher = _posted_voucher(db, aid, "sale_order", order_id)
    assert _tax(client, db) == (Decimal("1000"), Decimal("30"), 1)
    duplicate = _link(payload, order_id, quantity=10, rate=Decimal("0.03"))
    second = _post(client, duplicate)
    mcp = _sdk_sale(order_id, db)
    report = _tax(client, db)
    assert _except_new_invoice_evidence(db) == financial
    assert _posted_voucher(db, aid, "sale_order", order_id) == voucher
    assert Decimal(str(mcp["order"]["total_price"])) == Decimal("1030")
    LOG.info("distinct blue second HTTP=%s; quarterly net/tax/count=%s; MCP linked gross=%s",
             second.status_code, report, [x["amount_with_tax"] for x in mcp["invoices"]])
    assert second.status_code == 422, second.text
    assert second.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _business_rows(db) == original
    assert report == (Decimal("1000"), Decimal("30"), 1)
    assert [x["id"] for x in mcp["invoices"]] == [invoice.id]


def _seed_no_invoice(client, db):
    payload = _base_out_invoice_payload(client)
    pid = payload["items"][0]["product_id"]
    response = client.post("/api/sales/no-invoice", headers=_h(), json={
        "customer_id": payload["partner_id"], "business_date": "2026-06-15",
        "payment_status": "unpaid", "items": [{"product_id": pid, "quantity": 10,
                                              "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    })
    assert response.status_code == 200, response.text
    oid = response.json()["data"]["sale_id"]
    db.expire_all()
    order = db.query(SaleOrder).filter_by(account_id=get_account_id(), id=oid).one()
    assert order.total_price_l1 == Decimal("1010") and order.tax_amount_l1 == Decimal("10")
    assert order.source_invoice_id is None
    return payload, oid


def test_legal_same_day_split_invoice_retains_original_finance_and_rejects_extra(client, db, authenticated_cash_mcp):
    from mcp_server import tools

    aid = get_account_id()
    _select_book(tools, aid)
    payload, oid = _seed_no_invoice(client, db)
    original = _except_new_invoice_evidence(db)
    first = _link(payload, oid, quantity=4, rate=Decimal("0.01"))
    second = _link(payload, oid, quantity=6, rate=Decimal("0.01"))
    r1 = _post(client, first)
    assert r1.status_code == 200, r1.text
    assert _except_new_invoice_evidence(db) == original
    r2 = _post(client, second)
    assert r2.status_code == 200, r2.text
    assert _except_new_invoice_evidence(db) == original
    mcp = _sdk_sale(oid, db)
    actual = db.query(Invoice).filter_by(account_id=aid, related_order_id=oid,
                                        related_order_type="sale_order").all()
    assert sorted(i.amount_with_tax_l1 for i in actual) == [Decimal("404"), Decimal("606")]
    assert sorted(Decimal(str(i["amount_with_tax"])) for i in mcp["invoices"]) == [Decimal("404"), Decimal("606")]
    before = _business_rows(db)
    extra = _post(client, _link(payload, oid, quantity=1, rate=Decimal("0.01")))
    LOG.info("same-day 4+6 split preserves exactly one real sale, extra HTTP=%s", extra.status_code)
    assert extra.status_code == 422, extra.text
    assert extra.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _business_rows(db) == before
    assert "累计蓝票价税合计" in extra.json()["error"]["data"]["details"]
    replay = _post(client, first)
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "INVOICE_DUPLICATE_NUMBER"
    assert replay.json()["error"]["data"]["existing_id"] == _invoice(db, aid, first).id
    assert _business_rows(db) == before

def test_explicit_tax_capacity_exceeded_even_when_price_fits(client, db, fresh_tables):
    payload, oid = _seed_no_invoice(client, db)
    # Actual special invoice 400+12 fits original gross 1010 but exceeds confirmed tax 10.
    request = _link(payload, oid, quantity=4, rate=Decimal("0.03"))
    request["invoice_type"] = "special"
    before = _business_rows(db)
    rejected = _post(client, request)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "累计蓝票税额" in rejected.json()["error"]["data"]["details"]
    assert _business_rows(db) == before


def test_two_distinct_concurrent_blue_invoices_cannot_overfill_original(client, db, fresh_tables):
    payload, oid = _seed_no_invoice(client, db)
    before = _except_new_invoice_evidence(db)
    gate = Barrier(2)

    def submit(request):
        gate.wait(timeout=20)
        return _post(client, request)

    requests = [_link(payload, oid, quantity=6, rate=Decimal("0.01")) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(submit, request) for request in requests]
        responses = [job.result(timeout=60) for job in jobs]
    assert sorted(r.status_code for r in responses) == [200, 422], [r.text for r in responses]
    refused = next(r for r in responses if r.status_code == 422)
    assert refused.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "累计蓝票价税合计" in refused.json()["error"]["data"]["details"]
    actual = db.query(Invoice).filter_by(account_id=get_account_id(), related_order_id=oid,
                                        related_order_type="sale_order").all()
    assert len(actual) == 1
    assert actual[0].amount_with_tax_l1 == Decimal("606") and actual[0].tax_amount_l1 == Decimal("6")
    assert _except_new_invoice_evidence(db) == before
    # Explicitly fill the remaining 404, not a content-based deduplication of sales.
    r = _post(client, _link(payload, oid, quantity=4, rate=Decimal("0.01")))
    assert r.status_code == 200, r.text
    db.expire_all()
    invoices = db.query(Invoice).filter_by(account_id=get_account_id(), related_order_id=oid,
                                          related_order_type="sale_order").all()
    assert sorted(i.amount_with_tax_l1 for i in invoices) == [Decimal("404"), Decimal("606")]
    assert _except_new_invoice_evidence(db) == before


def test_historical_unlinked_blue_invoice_cannot_overfill_through_update(client, db, fresh_tables):
    payload, source_id = _seed_no_invoice(client, db)
    first = _link(payload, source_id, quantity=4, rate=Decimal("0.01"))
    seed = _post(client, first)
    assert seed.status_code == 200, seed.text
    aid = get_account_id()
    historical = _invoice(db, aid, first)
    historical_id = historical.id
    # A real second sale to the same customer with independent original facts.
    second = deepcopy(payload)
    second.update(invoice_type="special", invoice_no=_next_inv_no())
    created = _post(client, second)
    assert created.status_code == 200, created.text
    target_id = created.json()["data"]["related_order_id"]
    assert target_id != source_id
    target_voucher = _posted_voucher(db, aid, "sale_order", target_id)
    # Only this isolated historical copy has a missing link. The original DB and
    # its protections remain untouched; this was a link-only invoice, not an
    # original source_invoice_id driver.
    db.load_history((historical, {"related_order_type": None, "related_order_id": None}))
    body = {"related_order_type": "sale_order", "related_order_id": target_id}
    before = _business_rows(db)
    result = client.put(f"/api/invoices/{historical_id}", headers=_h(), json=body)
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "累计蓝票价税合计" in result.json()["error"]["data"]["details"]
    assert _business_rows(db) == before
    assert _posted_voucher(db, aid, "sale_order", target_id) == target_voucher
    # Explicitly correct the detached history back onto the actual first sale.
    original = _except_new_invoice_evidence(db)
    restored = client.put(f"/api/invoices/{historical_id}", headers=_h(),
                          json={"related_order_type": "sale_order", "related_order_id": source_id})
    assert restored.status_code == 200, restored.text
    row = _invoice(db, aid, first)
    assert row.id == historical_id and row.related_order_id == source_id
    assert _except_new_invoice_evidence(db) == original
