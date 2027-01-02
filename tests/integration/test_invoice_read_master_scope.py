"""Actual invoice list/detail must not trust an unscoped historical product link."""
import logging
from decimal import Decimal as D

import pytest

from models import InvoiceItem, Product
from test_support.auth import test_auth_headers as _test_auth_headers
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_report_trace_invoice_master_scope import _sale
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _scope,
)
from tests.integration.test_invoice_reverse_fixed_asset import (
    _create_product, _create_asset_invoice, _create_red_invoice,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _detail(client, scope, invoice_id):
    return client.get(f"/api/invoices/{invoice_id}", headers=scope)


def _list(client, scope):
    return client.get("/api/invoices", headers=scope)


def _check_own(data, facts):
    assert data["id"] == facts["invoice_id"]
    item, = data["items"]
    assert (item["id"], item["product_id"], item["product_name"]) == (
        facts["item_id"], facts["product_id"], facts["product_name"])
    assert item["quantity"] == 1
    assert D(str(item["total_price"])) == facts["net"]
    assert D(str(item["tax_amount"])) == facts["net"] * D("0.01")
    assert D(str(item["amount_with_tax"])) == facts["net"] * D("1.01")
    assert item["original_invoice_item_id"] is None
    assert data["counterparty_name"] == facts["customer_name"]
    assert D(str(data["amount_with_tax"])) == facts["net"] * D("1.01")


def _positive(client, scope, facts, foreign):
    data = _ok(_detail(client, scope, facts["invoice_id"]))
    _check_own(data, facts)
    listed = _ok(_list(client, scope))
    assert listed["total"] == 1 and len(listed["items"]) == 1
    _check_own(listed["items"][0], facts)
    assert foreign["product_name"] not in str(data)
    assert foreign["product_name"] not in str(listed)
    denied = _detail(client, scope, foreign["invoice_id"])
    assert denied.status_code == 404 and denied.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert foreign["product_name"] not in denied.text


@pytest.mark.parametrize("broken", ["foreign", "missing"])
def test_invoice_list_and_detail_do_not_read_unproved_historical_master(client, db, fresh_tables, broken):
    a = _scope(client)
    b = _another_book(client, a, f"invoice-read-{broken}")
    own = _sale(client, db, a, "A", D("100.00"))
    other = _sale(client, db, b, "B", D("301.00"))
    assert own["product_id"] != other["product_id"] and own["account_id"] != other["account_id"]
    _positive(client, a, own, other)
    _positive(client, b, other, own)
    db.rollback()
    original_engine = db.get_bind()
    original = _physical_snapshot(original_engine)
    if broken == "foreign":
        linked_product = db.get(Product, other["product_id"])
        assert linked_product.account_id == other["account_id"] != own["account_id"]
        damaged_id = linked_product.id
    else:
        assert broken == "missing"
        damaged_id = max(row.id for row in db.query(Product.id)) + 1000
        assert db.get(Product, damaged_id) is None
    source = db.get(InvoiceItem, own["item_id"])
    assert source.product_id == own["product_id"] != damaged_id
    db.load_history((source, {"product_id": damaged_id}))
    assert db.get_bind() is not original_engine
    assert _physical_snapshot(original_engine) == original
    assert db.get(InvoiceItem, own["item_id"]).product_id == damaged_id
    with db.get_bind().connect() as conn:
        fk_violations = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        if broken == "foreign":
            assert not fk_violations, fk_violations
        else:
            assert any(row[0] == "invoice_items" and row[1] == own["item_id"] for row in fk_violations)
    db.rollback()
    # The copied test DB has a new engine; initialize the actual fixture token
    # before taking all-table snapshots rather than excluding auth/audit tables.
    assert _test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
    assert _scope(client) == a and _scope(client, other["account_id"]) == b
    before = _physical_snapshot(db.get_bind())
    detail = _detail(client, a, own["invoice_id"])
    listed = _list(client, a)
    logger.info("SYNTHETIC_INVOICE_MASTER_READ %s detail=%s:%s list=%s:%s",
                broken, detail.status_code, detail.text, listed.status_code, listed.text)
    # An already-linked invoice retains the original lock/error priority even
    # if its saved product link is damaged. The new read check cannot unlock it.
    locked = client.put(f"/api/invoices/{own['invoice_id']}", headers=a, json={"notes": "不可改已确认票"})
    assert locked.status_code == 409, locked.text
    assert locked.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    _positive(client, b, other, own)
    assert _physical_snapshot(db.get_bind()) == before
    assert _physical_snapshot(original_engine) == original
    for response in (detail, listed):
        assert response.status_code == 409, (response.status_code, response.text)
        error = response.json()["error"]
        assert error["code"] == "DATA_INTEGRITY_ERROR"
        assert error["data"] == {
            "details": f"发票 #{own['invoice_id']} 原商品主档归属无法在本账核实，请核对历史关联"}
        assert other["product_name"] not in response.text


def test_real_header_only_red_invoice_keeps_empty_items_and_exact_amount(client, db, fresh_tables):
    scope = _scope(client)
    product = _create_product(client)
    blue, asset = _create_asset_invoice(client, product, invoice_no="FA-INV-SCOPE-BLUE")
    red = _create_red_invoice(client, blue, asset, invoice_no="FA-INV-SCOPE-RED")
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    detail = _ok(_detail(client, scope, red))
    listed = _ok(_list(client, scope))
    summary, = [row for row in listed["items"] if row["id"] == red]
    for result in (detail, summary):
        assert result["items"] == []
        assert result["related_original_invoice_id"] == blue
        assert result["related_order_id"] == asset
        assert D(str(result["amount_with_tax"])) == D("-11300.00")
    assert _physical_snapshot(db.get_bind()) == before


def test_editable_legacy_invoice_never_commits_note_then_rejects_bad_receipt(client, db, fresh_tables):
    from factories import api_create_product
    from models import Invoice
    from tests.integration.test_invoice_update import _create_manual_invoice

    a = _scope(client)
    # Explicit legacy-only unlinked header fixture, then both line writes are by
    # the actual authenticated UpdateInvoice endpoint; no modern unlinked create.
    invoice_id = _create_manual_invoice(client, db=db)
    product_a, _ = api_create_product(client, a, name="合成旧票原商品")
    product_a2, _ = api_create_product(client, a, name="合成旧票替换商品")

    def line(pid):
        return {"product_id": pid, "quantity": 1, "unit_price": "100.00",
                "tax_rate": "0.13", "tax_amount": "13.00", "amount_with_tax": "113.00"}

    url = f"/api/invoices/{invoice_id}"
    first = _ok(client.put(url, headers=a, json={"items": [line(product_a)]}))
    assert first["data"]["items"][0]["product_id"] == product_a
    replacement = _ok(client.put(url, headers=a, json={"items": [line(product_a2)]}))
    assert replacement["data"]["items"][0]["product_id"] == product_a2
    assert replacement["data"]["items"][0]["product_name"] == "合成旧票替换商品"
    own = _ok(_detail(client, a, invoice_id))
    assert own["can_edit"] is True and own["related_order_id"] is None
    assert D(str(own["amount_with_tax"])) == D("113.00")
    b = _another_book(client, a, "invoice-editable-receipt")
    foreign, _ = api_create_product(client, b, name="合成异账不应泄漏商品")
    assert db.get(Product, foreign).account_id == int(b["X-Account-ID"]) != int(a["X-Account-ID"])
    db.rollback()
    source_engine = db.get_bind()
    source_before = _physical_snapshot(source_engine)
    row, = db.get(Invoice, invoice_id).items
    item_id = row.id
    assert row.product_id == product_a2 != foreign
    db.load_history((row, {"product_id": foreign}))
    assert db.get(InvoiceItem, item_id).product_id == foreign
    assert _physical_snapshot(source_engine) == source_before
    assert _test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
    assert _scope(client) == a
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    written = client.put(url, headers=a, json={"notes": "此次备注不得落库"})
    db.rollback()
    current = db.get(Invoice, invoice_id)
    after = _physical_snapshot(db.get_bind())
    changed = [left[0] for left, right in zip(before, after) if left != right]
    logger.info("SYNTHETIC_INVOICE_RETAINED_PRODUCT status=%s notes=%r changed=%r response=%s",
                written.status_code, current.notes, changed, written.text)
    assert written.status_code == 409, (written.status_code, written.text, changed)
    assert written.json()["error"]["code"] == "DATA_INTEGRITY_ERROR"
    assert "合成异账不应泄漏商品" not in written.text
    assert current.notes != "此次备注不得落库"
    assert after == before
    assert _physical_snapshot(source_engine) == source_before
