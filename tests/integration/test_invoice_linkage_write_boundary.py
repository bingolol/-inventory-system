"""Actual invoice link preflight never writes; difference evidence needs a real command."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

import models
from crud.invoice_linkage import (
    _register_purchase_invoice_discrepancy, validate_link_target,
)
from errors import BusinessError, ErrorCode
from tests.factories import (
    api_create_customer, api_create_opening_stock, api_create_product, api_create_supplier,
)
from services.invoice_partner import resolve_invoice_partner
from tests.helpers import get_account_id, make_headers
from tests.integration.test_purchase_invoice_discrepancy_316 import (
    _post_invoice_link_existing, _post_no_invoice, _product, _supplier,
)
from tests.integration.test_purchase_invoice_linked_advance_result import _physical


def _snapshot(db):
    db.rollback()
    db.expire_all()
    return dict(_physical(db.get_bind()))


def test_purchase_link_validation_read_only_and_actual_command_owns_difference(client, db):
    aid = get_account_id()
    supplier_id, supplier_name = _supplier(client)
    pid = _product(client)
    purchase = _post_no_invoice(client, supplier_id=supplier_id, items=[
        {"product_id": pid, "quantity": 10, "unit_price": "100.00"}])
    assert purchase.status_code == 200, purchase.text
    oid = purchase.json()["data"]["purchase_id"]
    projected = SimpleNamespace(
        id=None, account_id=aid, related_order_id=oid, related_order_type="purchase_order",
        counterparty_name=supplier_name, amount_with_tax_l1=Decimal("1212"), invoice_no="UNPOSTED-PROJECTION",
    )
    before = _snapshot(db)
    # An expressly requested purchase validation on a mismatched amount is
    # still a read-only operation, even with the supplier/supplement gates enabled.
    for _ in range(2):
        assert validate_link_target(
            db, aid, "purchase_order", oid, invoice=projected,
            counterparty_name=supplier_name, supplier_recheck=True, purchase_gates=True,
        ) is None
        # Check before any rollback, including a write merely staged or flushed
        # in this very session; committed readback alone would hide it.
        assert not db.new and not db.dirty and not db.deleted
        assert db.query(models.PurchaseInvoiceDiscrepancy).count() == 0
        assert db.query(models.OperationLog).filter_by(
            account_id=aid, entity_type="purchase_invoice_discrepancy").count() == 0
        assert _snapshot(db) == before
    assert db.query(models.PurchaseInvoiceDiscrepancy).count() == 0

    # Same real original order, but a formal HTTP invoice now actually creates
    # the difference, its single audit and associated original invoice row.
    response = _post_invoice_link_existing(
        client, counterparty_name=supplier_name, product_id=pid,
        unit_price="121.20", related_order_id=oid)
    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.query(models.Invoice).filter_by(account_id=aid, id=response.json()["entity_id"]).one()
    difference = db.query(models.PurchaseInvoiceDiscrepancy).filter_by(
        account_id=aid, invoice_id=invoice.id, purchase_order_id=oid).one()
    assert (difference.invoice_total_l1, difference.purchase_total_l1, difference.difference_l1) == (
        Decimal("1212"), Decimal("1000"), Decimal("212"))
    assert db.query(models.OperationLog).filter_by(
        account_id=aid, entity_type="purchase_invoice_discrepancy",
        entity_id=difference.id, operation="create").count() == 1
    linked = _snapshot(db)
    for table in ("account_moves", "account_move_lines", "ledger_account_balances",
                  "stock_moves", "inventory", "purchase_orders", "purchase_items"):
        assert linked[table] == before[table]
    # Even an existing valid invoice/target cannot use the internal writer
    # from a read context; an existing idempotent evidence row is not authority.
    with pytest.raises(BusinessError) as rejected:
        _register_purchase_invoice_discrepancy(db, aid, invoice, oid, operator="user")
    assert rejected.value.code is ErrorCode.RULE_VIOLATION
    assert _snapshot(db) == linked


def test_invoice_link_cross_account_rejected_without_business_write(client, db):
    aid = get_account_id()
    supplier_id, _ = _supplier(client)
    pid = _product(client)
    purchase = _post_no_invoice(client, supplier_id=supplier_id, items=[
        {"product_id": pid, "quantity": 10, "unit_price": "100.00"}])
    assert purchase.status_code == 200, purchase.text
    oid = purchase.json()["data"]["purchase_id"]
    other = client.post("/api/accounts", headers=make_headers(account_id=aid), json={
        "name": "合成外账发票", "code": "LINK-OTHER", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    other_id = other.json()["id"]
    headers = make_headers(account_id=other_id)
    supplier_other, _ = api_create_supplier(client, headers)
    product_other, _ = api_create_product(client, headers)
    supplier_name = db.query(models.Supplier).filter_by(
        account_id=other_id, id=supplier_other).one().name
    before = _snapshot(db)

    with pytest.raises(BusinessError) as rejected:
        validate_link_target(db, other_id, "purchase_order", oid, purchase_gates=True)
    assert rejected.value.code is ErrorCode.ORDER_NOT_FOUND
    assert _snapshot(db) == before

    response = client.post("/api/invoices/quick", headers=headers, json={
        "invoice_no": "INV-OTHER-LINK-001", "direction": "in", "invoice_type": "ordinary",
        "certification_status": "n_a", "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "合成外账", "issue_date": "2026-06-01",
        "tax_amount": "0", "tax_rate": "0", "amount_with_tax": "1212",
        "purchase_order_action": "link_existing", "related_order_id": oid,
        "items": [{"product_id": product_other, "quantity": 10,
                   "unit_price": "121.20", "tax_rate": "0"}],
    })
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR", response.text
    after = _snapshot(db)
    old_logs, new_logs = before.pop("operation_logs"), after.pop("operation_logs")
    assert set(old_logs) <= set(new_logs)
    assert after == before


@pytest.mark.parametrize("direction", ["in", "out"])
def test_invoice_party_resolution_read_only_and_formal_order_uses_same_source(client, db, direction):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    create_partner = api_create_supplier if direction == "in" else api_create_customer
    model = models.Supplier if direction == "in" else models.Customer
    group_name = "同名发票往来方"
    first, _ = create_partner(client, headers, name=group_name)
    second, _ = create_partner(client, headers, name=group_name)
    unique, _ = create_partner(client, headers, name="唯一发票往来方")
    # The other party type's identically named row is irrelevant to this direction.
    (api_create_customer if direction == "in" else api_create_supplier)(
        client, headers, name=group_name)
    other = client.post("/api/accounts", headers=headers, json={
        "name": "外账发票往来", "code": "PARTY-OTHER", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    foreign_aid = other.json()["id"]
    foreign, _ = create_partner(client, make_headers(account_id=foreign_aid), name=group_name)
    pid, _ = api_create_product(client, headers, track_inventory=True)
    if direction == "out":
        api_create_opening_stock(client, headers, [(pid, 10, "50.00")], date="2026-08-01")

    before = _snapshot(db)
    assert resolve_invoice_partner(db, aid, direction, " 唯一发票往来方 ").id == unique
    assert resolve_invoice_partner(db, aid, direction, group_name, partner_id=second).id == second
    # Already-confirmed real relation can use a different display name; an
    # unconfirmed selection cannot, and explicit facts must not contradict it.
    assert resolve_invoice_partner(
        db, aid, direction, "票面别名", confirmed={"partner_id": second}, partner_id=second,
    ).id == second
    for name, kwargs in (
        (group_name, {}),
        ("无此往来方", {}),
        ("票面别名", {"partner_id": second}),
        (group_name, {"partner_id": foreign}),
        (group_name, {"confirmed": {"partner_id": second}, "partner_id": first}),
    ):
        with pytest.raises(BusinessError) as exc:
            resolve_invoice_partner(db, aid, direction, name, **kwargs)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert not db.new and not db.dirty and not db.deleted
    assert _snapshot(db) == before

    common = {
        "direction": direction, "invoice_type": "ordinary", "certification_status": "n_a",
        "is_red_invoice": False,
        "counterparty_name": group_name, "seller_name": group_name, "buyer_name": group_name,
        "issue_date": "2026-10-08", "business_date": "2026-09-30",
        "amount_with_tax": "101", "tax_amount": "1", "tax_rate": "0.01",
        "payment_method": "company",
        "items": [{"product_id": pid, "quantity": 1, "unit_price": "100", "tax_rate": "0.01"}],
    }
    if direction == "in":
        common.update(purchase_order_action="auto_create", purpose="resale")
    else:
        common.update(sale_order_action="auto_create")

    def submit(suffix, **fields):
        return client.post("/api/invoices/quick", headers=headers,
                           json={**common, **fields, "invoice_no": f"PARTY-{direction.upper()}-{suffix}"})

    # Real parent-plan rejection, not just a unit helper; no partially posted
    # order, invoice, customer/supplier, cash or stock evidence.
    for suffix, fields, detail in (
        ("AMBIGUOUS", {}, "发票自动建单须明确选择同账真实往来方"),
        ("FOREIGN", {"partner_id": foreign}, "明确选择的往来方不属于当前账本"),
        ("MISMATCH", {"partner_id": unique}, "所选实际往来方与票面交易对方不同"),
    ):
        prior = _snapshot(db)
        response = submit(suffix, **fields)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR", response.text
        assert detail in response.json()["error"]["data"]["details"], response.text
        after = _snapshot(db)
        old_logs, new_logs = prior.pop("operation_logs"), after.pop("operation_logs")
        assert set(old_logs) <= set(new_logs)
        assert after == prior

    # Both order write orchestration and its independent impact validation
    # must agree on the explicitly chosen ID, despite identical names.
    response = submit("SELECTED", partner_id=second)
    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.query(models.Invoice).filter_by(account_id=aid,
                                                invoice_no=f"PARTY-{direction.upper()}-SELECTED").one()
    order_model = models.PurchaseOrder if direction == "in" else models.SaleOrder
    order = db.query(order_model).filter_by(account_id=aid, id=invoice.related_order_id,
                                          source_invoice_id=invoice.id).one()
    assert (order.supplier_id if direction == "in" else order.customer_id) == second
    assert order.total_price_l1 == Decimal("101")
    assert not db.query(model).filter_by(account_id=aid, id=foreign).count()
