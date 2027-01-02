"""Actual report-trace must not read foreign invoice-item or customer masters."""
import logging
from decimal import Decimal

import pytest

from factories import api_create_customer, api_create_product
import models
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _rejected, _report, _scope, _snapshot,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)
D = Decimal
ANCHOR = "quarterly:2026-01-01:2026-03-31"


def _sale(client, db, scope, suffix, net):
    account_id = int(scope["X-Account-ID"])
    product_name = f"合成-{suffix}-商品主档"
    customer_name = f"合成-{suffix}-客户主档"
    product_id, _ = api_create_product(client, scope, name=product_name, track_inventory=False)
    customer_id, _ = api_create_customer(client, scope, name=customer_name)
    tax = (net * D("0.01")).quantize(D("0.01"))
    number = f"SYNTH-TRACE-MASTER-{suffix}-2026"
    result = _ok(client.post("/api/invoices/quick", headers=scope, json={
        "invoice_no": number, "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": str(net + tax), "tax_amount": str(tax), "tax_rate": "0.01",
        "counterparty_name": customer_name, "seller_name": f"合成销方-{suffix}",
        "buyer_name": customer_name, "partner_id": customer_id,
        "issue_date": "2026-03-10", "business_date": "2026-03-10",
        "sale_order_action": "auto_create", "certification_status": "n_a",
        "is_red_invoice": False, "items": [{"product_id": product_id, "quantity": 1,
            "unit_price": str(net), "tax_rate": "0.01", "tax_amount": str(tax),
            "amount_with_tax": str(net + tax)}],
    }))
    db.rollback()
    invoice = db.query(models.Invoice).filter_by(account_id=account_id, invoice_no=number).one()
    assert invoice.id == result["entity_id"]
    order = db.get(models.SaleOrder, invoice.related_order_id)
    assert order.account_id == account_id and order.customer_id == customer_id
    item, = invoice.items
    assert item.product_id == product_id and item.total_price_l1 == net
    return {"account_id": account_id, "invoice_id": invoice.id, "order_id": order.id,
            "item_id": item.id, "customer_id": customer_id, "customer_name": customer_name,
            "product_id": product_id, "product_name": product_name, "net": net}


def _trace(client, scope):
    return client.get("/api/report-trace", headers=scope, params={
        "anchor_key": ANCHOR, "statement": "income_statement", "line": "IS-1",
        "column": "period_amount",
    })


def _source(trace):
    found = [source for part in trace["components"] for source in part["sources"]
             if source["source_type"] == "invoice"]
    assert len(found) == 1, trace["components"]
    return found[0]


def _positive(client, scope, facts):
    data = _ok(_trace(client, scope))
    source = _source(data)
    assert D(data["amount"]) == facts["net"]
    assert data["coverage_status"] == "complete"
    assert int(source["source_id"]) == facts["invoice_id"]
    assert source["first_item_name"] == facts["product_name"]
    assert source["counterparty_master_name"] == facts["customer_name"]
    assert source["counterparty_name"] == facts["customer_name"]
    return data


@pytest.mark.parametrize("bad_relation", ["product", "customer"])
def test_invoice_trace_never_certifies_foreign_master_in_copied_history(client, db, bad_relation):
    a = _scope(client)
    b = _another_book(client, a, f"master-{bad_relation}")
    own = _sale(client, db, a, "A", D("100.00"))
    foreign = _sale(client, db, b, "B", D("301.00"))
    assert own["account_id"] != foreign["account_id"]
    _positive(client, a, own)
    _positive(client, b, foreign)
    db.rollback()
    original_engine = db.get_bind()
    original_rows = _snapshot(original_engine)

    # Only the copied historical relation is corrupted. Both the real invoice
    # and the real product/customer still exist; FK validation alone cannot
    # express that their account IDs must agree.
    if bad_relation == "product":
        model, identity = models.InvoiceItem, own["item_id"]
        foreign_key, foreign_id = "product_id", foreign["product_id"]
    else:
        model, identity = models.SaleOrder, own["order_id"]
        foreign_key, foreign_id = "customer_id", foreign["customer_id"]
    db.load_history((db.get(model, identity), {foreign_key: foreign_id}))
    assert db.get_bind() is not original_engine
    assert _snapshot(original_engine) == original_rows
    assert getattr(db.get(model, identity), foreign_key) == foreign_id
    with db.get_bind().connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    db.rollback()
    assert _scope(client) == a
    assert _scope(client, foreign["account_id"]) == b
    stable = _snapshot(db.get_bind())

    response = _trace(client, a)
    observed = {"relation": bad_relation, "status": response.status_code}
    if response.status_code == 200:
        body = response.json()
        source = _source(body)
        observed.update(amount=body["amount"], coverage=body["coverage_status"],
                        first_item_name=source["first_item_name"],
                        counterparty_master_name=source["counterparty_master_name"])
    logger.info("FOREIGN_MASTER_TRACE %r", (observed,))

    # Base financial amount and unrelated ledger remain valid and no historical
    # relationship is changed by reading. Reject the disqualified source rather
    # than silently summarizing it as complete or borrowing the foreign name.
    report = _ok(_report(client, a))
    revenue = next(row for row in report["income_statement"] if row["line_no"] == 1)
    assert D(str(revenue["period_amount"])) == own["net"]
    _positive(client, b, foreign)
    assert _snapshot(db.get_bind()) == stable
    assert _snapshot(original_engine) == original_rows
    assert response.status_code == 409, observed
    _rejected(response)
    assert ("商品归属" if bad_relation == "product" else "客户归属") in response.text
    assert foreign["customer_name"] not in response.text and foreign["product_name"] not in response.text
