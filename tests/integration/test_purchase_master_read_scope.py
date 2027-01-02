"""Actual ReturnOrderDialog purchase read: protect permanent account master links."""
from decimal import Decimal
from uuid import uuid4
import logging

import pytest

import models
from factories import api_create_product, api_create_supplier
from helpers import get_entity_id
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import (
    _another_book, _ok, _rejected, _scope, _snapshot,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _purchase(client, db, scope, suffix, amount):
    product_name = f"合成采购商品-{suffix}"
    supplier_name = f"合成采购供应商-{suffix}"
    product_id, _ = api_create_product(client, scope, name=product_name, track_inventory=True)
    supplier_id, _ = api_create_supplier(client, scope, name=supplier_name)
    result = _ok(client.post("/api/purchases/no-invoice", headers=scope, json={
        "supplier_id": supplier_id, "business_date": "2026-03-10",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": str(amount)}],
        "idempotency_key": uuid4().hex,
    }))
    order_id = get_entity_id(result)
    db.rollback()
    order = db.query(models.PurchaseOrder).filter_by(
        account_id=int(scope["X-Account-ID"]), id=order_id).one()
    item, = order.items
    assert order.supplier_id == supplier_id and item.product_id == product_id
    assert order.total_price_l1 == amount and item.quantity_l1 == 1
    return {"order_id":order_id,"item_id":item.id,"account_id":order.account_id,
            "product_id":product_id,"supplier_id":supplier_id,"product_name":product_name,
            "supplier_name":supplier_name,"amount":amount}


def _detail(client, scope, facts):
    return client.get(f"/api/purchases/{facts['order_id']}", headers=scope)


def _positive(client,scope,facts):
    row=_ok(_detail(client,scope,facts))
    assert row["id"]==facts["order_id"]
    assert row["supplier_id"]==facts["supplier_id"] and row["supplier_name"]==facts["supplier_name"]
    item,=row["items"]
    assert item["product_id"]==facts["product_id"] and item["product_name"]==facts["product_name"]
    assert item["quantity"]==1 and Decimal(str(item["total_price"]))==facts["amount"]
    assert Decimal(str(row["total_price"]))==facts["amount"] and row["status"]=="completed"
    listed=_ok(client.get("/api/purchases",headers=scope))
    assert any(entry["id"]==row["id"] and entry["items"]==row["items"] for entry in listed["items"])
    return row


@pytest.mark.parametrize("role",["product","supplier"])
def test_purchase_foreign_master_history_blocks_detail_and_list(client,db,role):
    a=_scope(client)
    b=_another_book(client,a,f"purchase-master-{role}")
    own=_purchase(client,db,a,"A",Decimal("100.00"))
    other=_purchase(client,db,b,"B",Decimal("301.00"))
    _positive(client,a,own)
    _positive(client,b,other)
    denied=_detail(client,a,other)
    assert denied.status_code==404 and denied.json()["error"]["code"]=="ORDER_NOT_FOUND",denied.text
    db.rollback()
    original_engine=db.get_bind()
    original=_snapshot(original_engine)
    row=(db.get(models.PurchaseItem,own["item_id"]) if role=="product"
         else db.get(models.PurchaseOrder,own["order_id"]))
    field=f"{role}_id"
    assert getattr(row,field)==own[field]!=other[field]
    cls=type(row);identity=row.id
    db.load_history((row,{field:other[field]}))
    assert db.get_bind() is not original_engine and _snapshot(original_engine)==original
    assert getattr(db.get(cls,identity),field)==other[field]
    with db.get_bind().connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    db.rollback()
    assert _scope(client)==a and _scope(client,other["account_id"])==b
    before=_snapshot(db.get_bind())
    detail=_detail(client,a,own)
    listing=client.get("/api/purchases",headers=a)
    _positive(client,b,other)
    assert _snapshot(db.get_bind())==before and _snapshot(original_engine)==original
    observed={"role":role,"detail_status":detail.status_code,"list_status":listing.status_code}
    if detail.status_code==200:
        data=detail.json()
        observed.update(actual_supplier=data["supplier_name"],actual_product=data["items"][0]["product_name"],
                        actual_amount=data["total_price"])
    logger.info("FOREIGN_PURCHASE_MASTER %r",observed)
    for response in (detail,listing):
        assert response.status_code==409,observed
        _rejected(response)
        assert ("商品" if role=="product" else "供应商") in response.text
        assert other["product_name"] not in response.text and other["supplier_name"] not in response.text


@pytest.mark.parametrize("role",["product","supplier"])
def test_purchase_missing_master_is_not_a_normal_empty_label(client,db,role):
    a=_scope(client)
    own=_purchase(client,db,a,"A",Decimal("100.00"))
    _positive(client,a,own)
    db.rollback()
    original_engine=db.get_bind()
    original=_snapshot(original_engine)
    row=(db.get(models.PurchaseItem,own["item_id"]) if role=="product"
         else db.get(models.PurchaseOrder,own["order_id"]))
    cls=type(row);identity=row.id;field=f"{role}_id"
    master=models.Product if role=="product" else models.Supplier
    missing=max(r.id for r in db.query(master.id).all())+1000
    assert db.get(master,missing) is None
    db.load_history((row,{field:missing}))
    assert _snapshot(original_engine)==original
    assert getattr(db.get(cls,identity),field)==missing
    with db.get_bind().connect() as conn:
        violations=conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        assert any(r[0]==cls.__tablename__ and r[1]==identity for r in violations)
    db.rollback()
    # The independent historical clone has its own actual authenticated session.
    # Resolve its genuine scope first (as in the sales historical-read fixture),
    # so auth-token refresh is outside the assertion of a read's business effect.
    assert _scope(client)==a
    before=_snapshot(db.get_bind())
    response=_detail(client,a,own)
    assert _snapshot(db.get_bind())==before and _snapshot(original_engine)==original
    _rejected(response)
    assert ("商品" if role=="product" else "供应商") in response.text
