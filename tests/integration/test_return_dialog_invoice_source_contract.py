"""The actual GET contract consumed by the sale return red-invoice control."""
import pytest
from decimal import Decimal

from factories import api_create_customer, api_create_opening_stock, api_create_product
from helpers import get_account_id, make_headers
from models import Invoice
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_red_invoice_lines import _post_red, _red_items

pytestmark = pytest.mark.integration


def test_sale_return_red_and_blue_reads_use_real_sale_order_entity_type(client, db):
    _switch_to_general(client)
    aid = get_account_id()
    headers = _headers()
    # Use an actual opening stock source, not an unclassified first
    # count correction. Both items are explicitly opening goods.
    first_product, _ = api_create_product(client, headers, track_inventory=True)
    other_product, _ = api_create_product(client, headers, track_inventory=True)
    api_create_opening_stock(client, headers, [(first_product, 5, "50"), (other_product, 5, "50")])
    customer, _ = api_create_customer(client, headers, name="真实合成销售客户")
    def sale_invoice(product, quantity, number):
        net = Decimal(100 * quantity)
        tax = net * Decimal("0.13")
        result = client.post("/api/invoices/quick", headers=headers, json={
            "is_red_invoice": False, "certification_status": "n_a", "direction": "out",
            "invoice_type": "ordinary", "invoice_no": number, "tax_rate": "0.13",
            "tax_amount": str(tax), "amount_with_tax": str(net + tax),
            "counterparty_name": "真实合成销售客户", "seller_name": "合成账本",
            "buyer_name": "真实合成销售客户", "issue_date": "2026-06-15",
            "business_date": "2026-06-15", "sale_order_action": "auto_create", "partner_id": customer,
            "items": [{"product_id": product, "quantity": quantity, "unit_price": "100",
                       "tax_rate": "0.13", "tax_amount": str(tax), "amount_with_tax": str(net + tax)}],
        })
        assert result.status_code == 200, result.text
        return db.query(Invoice).filter_by(account_id=aid, invoice_no=number).one()

    blue = sale_invoice(first_product, 3, "RETURN-RED-SOURCE-A")
    blue_id, order_id = blue.id, blue.related_order_id
    red = _post_red(client, blue, _red_items(
        blue, [(0, 1, "-100.00", "-13.00", "-113.00")]))
    assert red.status_code == 200, red.text
    red_id = red.json()["data"]["id"]
    unrelated = sale_invoice(other_product, 2, "RETURN-RED-SOURCE-B")
    unrelated_id = unrelated.id
    assert unrelated.related_order_id != order_id

    enums = client.get("/api/enums", headers=headers)
    assert enums.status_code == 200, enums.text
    values = enums.json()["values"]["invoice_link_order_types"]
    assert "sale_order" in values
    assert "sale" not in values

    sale = client.get(f"/api/sales/{order_id}", headers=headers)
    assert sale.status_code == 200, sale.text
    assert sale.json()["id"] == order_id
    assert sale.json()["status"] == "completed"

    red_read = client.get(f"/api/invoices/{red_id}", headers=headers)
    assert red_read.status_code == 200, red_read.text
    red_body = red_read.json()
    assert red_body["id"] == red_id
    assert red_body["is_red_invoice"] is True
    assert red_body["change_type"] == "return"
    assert red_body["booked_date"] is None
    assert red_body["review_status"] == "confirmed"
    assert red_body["related_original_invoice_id"] == blue_id
    assert isinstance(red_body["invoice_no"], str)

    blue_read = client.get(f"/api/invoices/{blue_id}", headers=headers)
    assert blue_read.status_code == 200, blue_read.text
    blue_body = blue_read.json()
    assert blue_body["id"] == red_body["related_original_invoice_id"]
    assert blue_body["is_red_invoice"] is False
    assert blue_body["related_order_type"] == "sale_order"
    assert blue_body["related_order_id"] == sale.json()["id"]
    wrong_read = client.get(f"/api/invoices/{unrelated_id}", headers=headers)
    assert wrong_read.status_code == 200, wrong_read.text
    assert wrong_read.json()["is_red_invoice"] is False
    assert wrong_read.json()["related_order_type"] == "sale_order"
    assert wrong_read.json()["related_order_id"] != sale.json()["id"]

    # Even a real administrator selecting a different actual book cannot read
    # these source invoices just by knowing their integer identities.
    other = client.post("/api/accounts", headers=make_headers(account_id=aid), json={
        "name": "合成退货异账", "code": "RETURN-RED-OTHER", "type": "company",
        "taxpayer_type": "general", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    other_id = other.json()["id"]
    for invoice_id in (red_id, blue_id):
        denied = client.get(f"/api/invoices/{invoice_id}", headers=make_headers(account_id=other_id))
        assert denied.status_code == 404, denied.text
        assert denied.json()["error"]["code"] == "INVOICE_NOT_FOUND", denied.text
