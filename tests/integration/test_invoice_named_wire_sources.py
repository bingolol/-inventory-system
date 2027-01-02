"""Actual public invoice read facts for the three named frontend consumers."""
from decimal import Decimal

from tests.integration.test_invoice_update import _create_manual_invoice
from tests.integration.test_ledger_identity import _new, _physical_snapshot
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_red_invoice_original_order_link import _red_payload, _post_red
from tests.integration.test_red_invoice_lines import _sale_invoice
from tests.factories import headers


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_named_invoice_reads_exact_editable_red_blue_and_scope(client, db, fresh_tables):
    manual_id = _create_manual_invoice(client, db=db)
    _switch_to_general(client)
    blue, _ = _sale_invoice(client, db)
    blue_id, order_id = blue.id, blue.related_order_id
    created = _ok(_post_red(client, _red_payload(blue, related_order_type="sale_order",
                                                related_order_id=order_id)))
    red_id = created["entity_id"]
    other = _new(client, "合成发票读取隔离")
    db.rollback()
    before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs"))

    def read(invoice_id):
        return _ok(client.get(f"/api/invoices/{invoice_id}", headers=_headers()))

    manual = read(manual_id)
    assert manual["id"] == manual_id and manual["can_edit"] is True
    assert manual["is_red_invoice"] is False and manual["direction"] == "in"
    assert manual["invoice_type"] == "ordinary" and manual["certification_status"] == "n_a"
    assert manual["invoice_no"] and manual["counterparty_name"] == "虚构供应商"
    assert isinstance(manual["notes"], str) and "pdf_path" in manual
    assert manual["issue_date"].startswith("2026-06-15")
    assert tuple(Decimal(manual[key]) for key in (
        "amount_without_tax", "tax_amount", "amount_with_tax", "tax_rate")) == (
            Decimal("100"), Decimal("13"), Decimal("113"), Decimal("0.13"))

    red, original = read(red_id), read(blue_id)
    assert red["id"] == red_id and red["invoice_no"] and red["direction"] == "out"
    assert red["is_red_invoice"] is True and red["related_original_invoice_id"] == blue_id
    assert red["change_type"] == "return" and red["booked_date"] is None
    assert red["review_status"] in ("not_required", "confirmed")
    assert Decimal(red["amount_with_tax"]) == Decimal("-113")
    line, = red["items"]
    assert line["quantity"] == 1 and Decimal(line["amount_with_tax"]) == Decimal("-113")
    assert original["id"] == blue_id and original["is_red_invoice"] is False
    assert original["direction"] == red["direction"] and original["related_order_type"] == "sale_order"
    assert original["related_order_id"] == order_id
    assert original["invoice_no"] and original["counterparty_name"] and original["issue_date"]
    assert type(original["can_edit"]) is bool
    assert original["red_pending_count"] == 1 and original["red_status"] == "none"
    assert Decimal(original["red_applied_with_tax"]) == 0
    assert Decimal(original["remaining_with_tax"]) == Decimal(original["amount_with_tax"])
    original_line, = [row for row in original["items"] if row["id"] == line["original_invoice_item_id"]]
    assert line["product_id"] == original_line["product_id"]
    assert original_line["quantity"] > 0 and original_line["product_name"]
    for key in ("unit_price", "tax_rate", "total_price", "tax_amount", "amount_with_tax",
                "red_applied_quantity", "red_applied_with_tax", "remaining_quantity",
                "remaining_without_tax", "remaining_tax", "remaining_with_tax"):
        assert Decimal(original_line[key]).is_finite()

    rows = []
    for page in (1, 2, 3):
        listing = _ok(client.get("/api/invoices", headers=_headers(), params={"page": page, "page_size": 1}))
        assert listing["total"] == 3 and len(listing["items"]) == 1
        rows += listing["items"]
    assert {row["id"] for row in rows} == {manual_id, blue_id, red_id}
    assert [row for row in rows if row["is_red_invoice"] is False and row["red_status"] != "full"
            and row["items"]] == [original]

    for invoice_id in (manual_id, red_id, blue_id):
        rejected = client.get(f"/api/invoices/{invoice_id}", headers=headers(other["id"]))
        assert rejected.status_code == 404
        assert rejected.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    outside = _ok(client.get("/api/invoices", headers=headers(other["id"])))
    assert outside["items"] == [] and outside["total"] == 0
    db.rollback()
    assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens", "operation_logs")) == before
