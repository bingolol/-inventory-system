"""VAT source reconciliation when an actual uninvoiced sale later receives blue invoices."""
from copy import deepcopy
from decimal import Decimal
from datetime import datetime
from uuid import uuid4


from helpers import get_account_id
from tests.integration.test_invoice_to_sale_order import (
    _base_out_invoice_payload, _business_rows, _except_new_invoice_evidence, _h, _next_inv_no, _post,
)


def _original_sale(client):
    payload = _base_out_invoice_payload(client)
    response = client.post("/api/sales/no-invoice", headers=_h(), json={
        "customer_id": payload["partner_id"], "business_date": "2026-06-15",
        "payment_status": "unpaid",
        "items": [{"product_id": payload["items"][0]["product_id"], "quantity": 10,
                   "gross_unit_price": "101.00"}],
        "idempotency_key": uuid4().hex,
    })
    assert response.status_code == 200, response.text
    return payload, response.json()["data"]["sale_id"]


def _issue_linked(client, payload, order_id, quantity, issue_date="2026-06-15"):
    data = deepcopy(payload)
    net = Decimal(quantity) * Decimal("100")
    tax = Decimal(quantity) * Decimal("1")
    data.update(invoice_no=_next_inv_no(), invoice_type="ordinary", sale_order_action="link_existing",
                related_order_type="sale_order", related_order_id=order_id,
                issue_date=issue_date, amount_with_tax=str(net + tax), tax_amount=str(tax),
                tax_rate="0.01")
    data["items"][0].update(quantity=quantity, tax_rate="0.01", tax_amount=str(tax),
                            amount_with_tax=str(net + tax))
    response = _post(client, data)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _vat(client, db, quarter):
    before = _business_rows(db)
    response = client.get(f"/api/tax-report?year=2026&quarter={quarter}", headers=_h())
    assert _business_rows(db) == before
    return response


def test_partial_then_full_link_reclassifies_without_duplicating_vat(client, db):
    payload, order_id = _original_sale(client)
    original_financial = _except_new_invoice_evidence(db)
    expected = (Decimal("1000"), Decimal("10"))
    for quantity, unbilled in [(4, (Decimal("600"), Decimal("6"))), (6, (Decimal("0"), Decimal("0")))]:
        _issue_linked(client, payload, order_id, quantity)
        assert _except_new_invoice_evidence(db) == original_financial
        response = _vat(client, db, 2)
        assert response.status_code == 200, response.text
        report = response.json()
        assert (Decimal(str(report["output_total"])), Decimal(str(report["output_tax_l1"]))) == expected
        # The public report exposes the totals; the shared declaration source
        # additionally exposes the unbilled classification.
        from crud.finance.tax_declarations import aggregate_vat_invoices
        before_read = _business_rows(db)
        source = aggregate_vat_invoices(db, get_account_id(), datetime(2026, 4, 1), datetime(2026, 7, 1))
        assert (source["uninvoiced_revenue"], source["uninvoiced_tax_l1"]) == unbilled
        assert _business_rows(db) == before_read


def test_cross_period_unverified_reclassification_requires_reconciliation(client, db):
    payload, order_id = _original_sale(client)
    _issue_linked(client, payload, order_id, 4, issue_date="2026-07-15")
    earlier = _vat(client, db, 2)
    assert earlier.status_code == 200, earlier.text
    assert Decimal(str(earlier.json()["output_total"])) == Decimal("1000")
    later = _vat(client, db, 3)
    assert later.status_code == 422, later.text
    assert later.json()["error"]["code"] == "REPORT_CONTRACT_INVALID"
    assert "跨" in later.text and "核对" in later.text
