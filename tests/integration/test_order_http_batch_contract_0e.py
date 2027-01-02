"""True HTTP order PUT: guarded draft edits, batch attribution and rollback."""
from datetime import datetime
from decimal import Decimal
import uuid

import pytest

import database
import models
from commands.orders._order import UpdateOrderFieldsHandler
from errors import BusinessError, ErrorCode
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import make_headers
from models_finance import AccountMove, AccountMoveLine
from tests.integration.test_sale_items_edit import _create


H = make_headers(account_id=1)
D = Decimal


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _snapshot(db):
    """Read actual committed business rows and audit, never just counts."""
    assert not (db.new or db.dirty or db.deleted)
    db.rollback()
    return {
        name: tuple(tuple(row) for row in db.execute(table.select().order_by(*table.primary_key.columns)))
        for name, table in sorted(database.Base.metadata.tables.items())
    }


def _draft(db, client, kind):
    """A historical unposted editable draft, not a manufactured posted order.

    Ordinary public creation is invoice/actual order-driven. Only the initial
    no-voucher historical draft is fixture-seeded; each edit uses real HTTP.
    """
    product, _ = api_create_product(client, H)
    sale = kind == "sales"
    partner, _ = (api_create_customer if sale else api_create_supplier)(client, H)
    values = dict(account_id=1, order_no=f"DRAFT-{uuid.uuid4().hex[:12]}",
        order_type="retail", source_type="no_invoice", status="pending",
        payment_status="unpaid", total_price_l1=D(0), tax_amount_l1=D(0))
    if sale:
        order = models.SaleOrder(**values, sale_date_l1=datetime(2026, 6, 5),
            has_invoice_l1=False, customer_id=partner)
    else:
        order = models.PurchaseOrder(**values, purchase_date_l1=datetime(2026, 6, 5),
            payment_method="company", supplier_id=partner, inventory_account_code_l3="1405")
    db.add(order)
    db.commit()
    return order.id, product, partner


def _line(kind, product_id, quantity):
    if kind == "sales":
        return {"product_id": product_id, "quantity": quantity,
                "gross_unit_price": "101.00", "tax_rate": "0.01"}
    return {"product_id": product_id, "quantity": quantity,
            "unit_price": "50.00", "tax_rate": "0"}


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_real_put_draft_lines_and_fields_share_one_guarded_commit(client, db, kind):
    oid, pid, partner = _draft(db, client, kind)
    before = _snapshot(db)
    url = f"/api/{kind}/{oid}"
    for quantity in (1, 3):
        body = {"items": [_line(kind, pid, quantity)], "notes": f"已核对草稿数量{quantity}"}
        if kind == "sales":
            body["customer_id"] = partner
        else:
            body["inventory_account_code"] = "1405"
        response = client.put(url, headers=H, json=body)
        assert response.status_code == 200, response.text
        result = client.get(url, headers=H)
        assert result.status_code == 200, result.text
        order = result.json()
        assert order["status"] == "pending" and order["can_edit"] is True
        assert order["notes"] == body["notes"] and len(order["items"]) == 1
        assert order["items"][0]["product_id"] == pid and order["items"][0]["quantity"] == quantity
        assert D(str(order["total_price"])) == quantity * D("101" if kind == "sales" else "50")
        model = models.SaleOrder if kind == "sales" else models.PurchaseOrder
        db.expire_all()
        row = db.get(model, oid)
        assert row.account_id == 1 and row.items[0].quantity_l1 == quantity
        assert row.tax_amount_l1 == quantity * D("1" if kind == "sales" else "0")
    after = _snapshot(db)
    changed = {name for name in before if before[name] != after[name]}
    order_tables = {"sale_orders", "sale_items"} if kind == "sales" else {"purchase_orders", "purchase_items"}
    assert order_tables <= changed <= order_tables | {"operation_logs", "audit_logs"}
    assert len(after["operation_logs"]) == len(before["operation_logs"]) + 4


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_real_put_posted_order_rejected_at_actual_lock_and_no_financial_change(client, db, kind):
    sale_id, pid, _ = _create(client)  # real no-invoice purchase + real sale + posted stock/vouchers
    oid = sale_id if kind == "sales" else db.query(models.PurchaseOrder).one().id
    model = models.SaleOrder if kind == "sales" else models.PurchaseOrder
    original = db.get(model, oid)
    assert original.status == "completed"
    source = "sale_order" if kind == "sales" else "purchase_order"
    move = db.query(AccountMove).filter_by(source_type=source, source_id=oid,
        state="posted", is_reversal=False).one()
    assert db.query(AccountMoveLine).filter_by(move_id=move.id).count() >= 2
    # Both typed child branches must reach the actual posted-draft lock,
    # not a generic undeclared-envelope rejection.
    before = _snapshot(db)
    for payload in ({"notes": "禁止改已记账单"}, {"items": [_line(kind, pid, 4)]}):
        rejected = client.put(f"/api/{kind}/{oid}", headers=H, json=payload)
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "ORDER_NOT_EDITABLE", rejected.text
        assert _snapshot(db) == before


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_real_put_cannot_reach_other_ledger_order_or_product(client, db, kind):
    oid, pid, _ = _draft(db, client, kind)
    other = client.post("/api/accounts", headers=H, json={
        "type": "company", "name": "合成外账", "code": f"ORDER-OTHER-{uuid.uuid4().hex[:8]}",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "initial_effective_date": "2020-01-01",
    })
    assert other.status_code == 200, other.text
    h_other = make_headers(account_id=other.json()["id"])
    foreign_product, _ = api_create_product(client, h_other)
    url = f"/api/{kind}/{oid}"
    before = _snapshot(db)
    rejected = client.put(url, headers=h_other, json={"notes": "外账不能改原单"})
    assert rejected.status_code == 404, rejected.text
    assert rejected.json()["error"]["code"] == "ORDER_NOT_FOUND"
    assert _snapshot(db) == before
    rejected = client.put(url, headers=H, json={"items": [_line(kind, foreign_product, 3)]})
    assert rejected.status_code == 404, rejected.text
    assert rejected.json()["error"]["code"] == "PRODUCT_NOT_FOUND"
    assert _snapshot(db) == before
    # An authorized edit using the actual product is not disabled by the guard.
    assert client.put(url, headers=H, json={"items": [_line(kind, pid, 2)]}).status_code == 200


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_real_put_late_child_failure_rolls_back_earlier_line_replacement(client, db, monkeypatch, kind):
    oid, pid, _ = _draft(db, client, kind)
    url = f"/api/{kind}/{oid}"
    first = client.put(url, headers=H, json={"items": [_line(kind, pid, 1)]})
    assert first.status_code == 200, first.text
    old = _snapshot(db)
    reached = []
    actual = UpdateOrderFieldsHandler.handle

    def fail_after_actual_fields(self, command, session):
        # Forward to the real registered second child; intentionally fail only
        # after seeing the preceding child's actual physical row in this UOW.
        result = actual(self, command, session)
        session.flush()
        assert result.id == oid and result.items[0].quantity_l1 == 3
        assert result.notes == "合成后续失败"
        reached.append(result.id)
        raise BusinessError(ErrorCode.VALIDATION_ERROR, data={"details": "合成后续事务失败"})

    monkeypatch.setattr(UpdateOrderFieldsHandler, "handle", fail_after_actual_fields)
    rejected = client.put(url, headers=H, json={
        "items": [_line(kind, pid, 3)], "notes": "合成后续失败"})
    assert reached == [oid], rejected.text
    assert rejected.status_code == 422 and "合成后续事务失败" in rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _snapshot(db) == old
