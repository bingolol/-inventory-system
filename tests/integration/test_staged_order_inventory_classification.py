"""Staged documents recheck the existing classification at the actual posting entry."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from factories import api_create_customer, api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, headers
from models_finance import AccountMove
from policy import business_date as business_date_policy
from tests.integration.test_order_draft_boundary import _draft
from tests.integration.test_purchase_invoice_linked_advance_result import _lines
from tests.integration.test_source_history_protected_deletions import _snap

D = Decimal
DAY = date(2026, 6, 5)


def _create(client, path, payload):
    response = client.post(path, headers=headers(), json=payload)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _purchase(client, product, supplier, purpose, day, quantity):
    return _create(client, "/api/purchases/no-invoice", {"supplier_id": supplier,
        "business_date": day.isoformat(), "payment_method": "company", "payment_status": "unpaid",
        "purpose": purpose, "idempotency_key": uuid4().hex,
        "items": [{"product_id": product, "quantity": quantity, "unit_price": "25.00"}]})["purchase_id"]


def _assert_unposted(db, model, oid, source_kind, state):
    db.expire_all()
    order = db.query(model).filter_by(id=oid, account_id=get_account_id()).one()
    assert order.status == state
    ledger = get_existing_ledger_id(db, get_account_id())
    assert not db.query(AccountMove).filter_by(ledger_id=ledger, source_type=source_kind, source_id=oid).all()
    assert not db.query(models.StockMove).filter_by(account_id=get_account_id(), source_type=source_kind, source_id=oid).all()
    return order


@pytest.mark.parametrize("target", ["sale", "purchase_materials", "purchase_resale"])
@pytest.mark.parametrize("stage", ["suspended", "draft"])
@pytest.mark.parametrize("conflict", [False, True], ids=["compatible", "incompatible"])
def test_posting_rechecks_real_product_classification(client, db, fresh_tables, monkeypatch, target, stage, conflict):
    # Controlled synthetic business clock only: test genuinely staged source
    # facts, then advance the day. Do not alter any production clock or table.
    monkeypatch.setattr(business_date_policy, "_today", lambda: date(2026, 6, 3))
    sale = target == "sale"
    purpose = "materials" if target == "purchase_materials" else "resale"
    code = "1403" if purpose == "materials" else "1405"
    product, _ = api_create_product(client, headers())
    supplier, _ = api_create_supplier(client, headers())
    model, source_kind, resource = ((models.SaleOrder, "sale_order", "sales") if sale else
                                    (models.PurchaseOrder, "purchase_order", "purchases"))
    customer = api_create_customer(client, headers())[0] if sale else None
    if stage == "suspended":
        if sale:
            created = _create(client, "/api/sales/no-invoice", {"customer_id": customer, "business_date": DAY.isoformat(),
                "payment_status": "unpaid", "idempotency_key": uuid4().hex,
                "items": [{"product_id": product, "quantity": 2, "gross_unit_price": "50.50"}]})
            oid = created["sale_id"]
        else:
            oid = _purchase(client, product, supplier, purpose, DAY, 2)
        initial_state = "suspended"
        assert _assert_unposted(db, model, oid, source_kind, initial_state).status == initial_state
    else:
        assert stage == "draft"
        oid = _draft(db, resource).id
        fields = {"customer_id": customer} if sale else {"supplier_id": supplier, "inventory_account_code": code}
        price = {"gross_unit_price": "50.50"} if sale else {"unit_price": "25.00", "tax_rate": "0"}
        edited = client.put(f"/api/{resource}/{oid}", headers=headers(), json={**fields,
                        "items": [{"product_id": product, "quantity": 2, **price}]})
        assert edited.status_code == 200, edited.text
        initial_state = "pending"
        _assert_unposted(db, model, oid, source_kind, initial_state)

    # Both are accepted while there is no completed purchase classification.
    # The second source is posted first; a differing intended classification
    # cannot now reuse the single stock pool at another inventory account.
    incumbent_purpose = ("resale" if purpose == "materials" else "materials") if conflict else purpose
    incumbent_code = "1403" if incumbent_purpose == "materials" else "1405"
    incumbent_day = DAY if stage == "suspended" else date(2026, 6, 3)
    incumbent = _purchase(client, product, supplier, incumbent_purpose, incumbent_day, 4)
    if stage == "suspended":
        _assert_unposted(db, models.PurchaseOrder, incumbent, "purchase_order", "suspended")
        monkeypatch.setattr(business_date_policy, "_today", lambda: date(2026, 6, 6))
        confirmed = client.post(f"/api/purchases/{incumbent}/confirm-suspension", headers=headers())
        assert confirmed.status_code == 200, confirmed.text
    else:
        assert db.get(models.PurchaseOrder, incumbent).status == "completed"
        monkeypatch.setattr(business_date_policy, "_today", lambda: date(2026, 6, 6))
    db.expire_all()
    aid = get_account_id()
    ledger = get_existing_ledger_id(db, aid)
    incumbent_move = db.query(AccountMove).filter_by(ledger_id=ledger, source_type="purchase_order", source_id=incumbent,
                                                           state="posted", is_reversal=False).one()
    assert _lines(db, incumbent_move) == {incumbent_code: D("100"), "2202": D("-100")}
    assert incumbent_move.date_l1 == incumbent_day
    inv = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
    assert (inv.quantity_l4, inv.total_value_l4) == (4, D("100"))
    original = _assert_unposted(db, model, oid, source_kind, initial_state)
    assert original.items[0].product_id == product and original.items[0].quantity_l1 == 2
    before = _snap(db)
    if stage == "suspended":
        response = client.post(f"/api/{resource}/{oid}/confirm-suspension", headers=headers())
        assert response.status_code == (422 if conflict else 200), response.text
    else:
        response = client.put(f"/api/{resource}/{oid}", headers=headers(), json={"status": "completed"})
        assert response.status_code == (422 if conflict else 200), response.text
    if conflict:
        error = response.json()["error"]
        assert error["code"] == "INTAKE_CLASSIFICATION_CONFLICT", error
        assert _snap(db) == before
        _assert_unposted(db, model, oid, source_kind, initial_state)
    else:
        db.expire_all()
        order = db.get(model, oid)
        assert order.status == "completed"
        actual = db.query(AccountMove).filter_by(ledger_id=ledger, source_type=source_kind, source_id=oid,
                                                       state="posted", is_reversal=False).one()
        assert actual.date_l1 == DAY
        stock = db.query(models.StockMove).filter_by(account_id=aid, source_type=source_kind, source_id=oid,
                                                    product_id=product).one()
        assert stock.quantity_l1 == (-2 if sale else 2) and stock.total_cost_l2 == D("50")
        assert _lines(db, actual) == ({"1122": D("101"), "6001": D("-100"), "222103": D("-1"),
            "6401": D("50"), "1405": D("-50")} if sale else {code: D("50"), "2202": D("-50")})
        inv = db.query(models.Inventory).filter_by(account_id=aid, product_id=product).one()
        assert (inv.quantity_l4, inv.total_value_l4) == ((2, D("50")) if sale else (6, D("150")))
        assert _snap(db) != before
