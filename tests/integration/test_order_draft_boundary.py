"""销售、采购确认后保留历史记录。只有尚无业务的草稿可编辑、物理删除。"""
from datetime import datetime

import pytest

from factories import api_create_customer, api_create_supplier
from helpers import get_account_id
from models import Inventory, PurchaseOrder, SaleOrder
from models_finance import AccountMove, AccountPeriod
from services.accounting_periods import get_ledger
from tests.integration.test_sale_items_edit import _create, _h, _seed_stock


def _draft(db, kind):
    values = dict(account_id=get_account_id(), order_no="draft", order_type="retail",
                  source_type="no_invoice", status="pending", payment_status="unpaid")
    day = datetime(2026, 6, 5)
    if kind == "sales":
        order = SaleOrder(**values, sale_date_l1=day, has_invoice_l1=False)
    else:
        order = PurchaseOrder(**values, purchase_date_l1=day, payment_method="company")
    db.add(order)
    db.commit()
    return order


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_only_unposted_drafts_allow_edit_and_delete(client, db, kind):
    order = _draft(db, kind)
    url = f"/api/{kind}/{order.id}"
    listing = client.get(f"/api/{kind}", headers=_h()).json()["items"]
    assert next(row for row in listing if row["id"] == order.id)["can_edit"] is True
    response = client.put(url, headers=_h(), json={"notes": "录入中"})
    assert response.status_code == 200, response.text
    assert client.get(url, headers=_h()).json()["notes"] == "录入中"
    response = client.delete(url, headers=_h())
    assert response.status_code == 200, response.text
    assert client.get(url, headers=_h()).status_code == 404
    assert db.query(AccountMove).count() == 0


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_period_closed_also_locks_pending_drafts(client, db, kind):
    order = _draft(db, kind)
    db.add(AccountPeriod(ledger_id=get_ledger(db, get_account_id()).id, state="closed",
                         date_start=datetime(2026, 6, 1).date(), date_end=datetime(2026, 6, 30).date()))
    db.commit()
    url = f"/api/{kind}/{order.id}"
    assert client.get(url, headers=_h()).json()["can_edit"] is False
    for response in (client.put(url, json={"notes": "月结后修改"}, headers=_h()),
                     client.delete(url, headers=_h())):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "PERIOD_CLOSED"
    assert client.get(url, headers=_h()).json()["notes"] == ""


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_never_overwrite_or_reopen_posted_document(client, db, kind):
    sale_id, _, _ = _create(client)
    oid = sale_id if kind == "sales" else db.query(PurchaseOrder).one().id
    url = f"/api/{kind}/{oid}"
    original = client.get(url, headers=_h()).json()
    assert original["can_edit"] is False
    for change in ({"notes": "已改"}, {"image_url": "x"}, {"status": "cancelled", "notes": "x"},
                   {"items": [], "notes": "x"}):
        result = client.put(url, headers=_h(), json=change)
        assert result.status_code == 409, result.text
        assert client.get(url, headers=_h()).json() == original
    assert client.delete(url, headers=_h()).status_code == 403
    if kind == "purchases":
        assert client.post(f"/api/sales/{sale_id}/cancel", headers=_h()).status_code == 200
    else:
        assert original["status"] == "completed" and original["id"] == sale_id
    result = client.post(url + "/cancel", headers=_h())
    assert result.status_code == 200, result.text
    deleted = client.get(url, headers=_h()).json()
    assert deleted["status"] == "cancelled"
    assert deleted["items"] == original["items"]
    for change in ({"notes": "x"}, {"status": "completed"}):
        result = client.put(url, headers=_h(), json=change)
        assert result.status_code == 409, result.text
    assert client.get(url, headers=_h()).json() == deleted
    assert client.delete(url, headers=_h()).status_code == 403


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_draft_edits_do_not_post_and_confirmation_posts_once(client, db, kind):
    from crud.finance.tax_declarations import aggregate_vat_invoices
    from crud.inventory_classification import inventory_classification_state

    def check_reports(confirmed):
        if kind == "sales":
            totals = aggregate_vat_invoices(db, get_account_id(), datetime(2026, 6, 1), datetime(2026, 7, 1))
            assert totals["uninvoiced_revenue"] == (300 if confirmed else 0)
        else:
            codes, _ = inventory_classification_state(db, get_account_id(), [pid])
            # _seed_stock 已有一张已入账采购单，编辑草稿不应新增分类来源。
            assert codes[pid] == (["1405", "1405"] if confirmed else ["1405"])

    pid = _seed_stock(client)
    draft = _draft(db, kind)
    url = f"/api/{kind}/{draft.id}"
    if kind == "sales":
        customer_id, _ = api_create_customer(client, _h())
        fields = {"customer_id": customer_id}
        prices = {"gross_unit_price": "101.00"}
        expected_stock = 197
        expected_gross = 303
    else:
        supplier_id, _ = api_create_supplier(client, _h())
        fields = {"supplier_id": supplier_id, "inventory_account_code": "1405"}
        prices = {"unit_price": "50.00", "tax_rate": "0"}
        expected_stock = 203
        expected_gross = 150

    for qty in (1, 3):
        patch = {**fields, "items": [{"product_id": pid, "quantity": qty, **prices}]}
        changed = client.put(url, headers=_h(), json=patch)
        assert changed.status_code == 200, changed.text
        db.expire_all()
        assert draft.status == "pending" and draft.items[0].quantity_l1 == qty
        assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 200
        assert db.query(AccountMove).count() == 1

    check_reports(False)
    confirmed = client.put(url, headers=_h(), json={"status": "completed"})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["data"]["can_edit"] is False
    for patch in ({"status": "completed"}, {"notes": "已锁定"}):
        replay = client.put(url, headers=_h(), json=patch)
        assert replay.status_code == 409, replay.text
    db.expire_all()
    assert draft.status == "completed"
    assert draft.total_price_l1 == expected_gross
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == expected_stock
    assert db.query(AccountMove).count() == 2
    check_reports(True)


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_cancel_cannot_silently_ignore_unknown_edits(client, db, kind):
    sale_id, _, _ = _create(client)
    oid = sale_id if kind == "sales" else db.query(PurchaseOrder).one().id
    url = f"/api/{kind}/{oid}"
    rejected = client.put(url, headers=_h(), json={"status": "cancelled", "business_date": "2026-06-19"})
    assert rejected.status_code == 422, rejected.text
    assert client.get(url, headers=_h()).json()["status"] == "completed"
