"""销售改行的订单、库存、凭证和往来必须一致。"""
import uuid
from decimal import Decimal

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, SaleOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from account_codes import ACCOUNTS_RECEIVABLE


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _seed_stock(client, quantity=200, unit_price="50.00"):
    supplier_id, _ = api_create_supplier(client, _h())
    product_id, _ = api_create_product(client, _h())
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
        "idempotency_key": f"seed-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=_h())
    assert response.status_code == 200, response.text
    return product_id


def _ar(client, customer_id):
    response = client.get(f"/api/finance/receivable/partner/{customer_id}",
                          params={"partner_type": "customer", "as_of_date": "2026-12-31"}, headers=_h())
    assert response.status_code == 200, response.text
    return response.json()["balance"]


def _create(client):
    product_id = _seed_stock(client)
    customer_id, _ = api_create_customer(client, _h())
    created = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid", "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=_h())
    assert created.status_code == 200, created.text
    order_id = created.json()["data"]["sale_id"]
    return order_id, product_id, customer_id


def _line(product_id, quantity=3, price="101.00"):
    return {"product_id": product_id, "quantity": quantity, "gross_unit_price": price}


def test_edit_reposts_sale(client, db):
    order_id, product_id, customer_id = _create(client)
    for qty in (3, 4):
        result = client.put(f"/api/sales/{order_id}", headers=_h(),
                            json={"items": [_line(product_id, qty)]})
        assert result.status_code == 200, result.text
        db.expire_all()
        order = db.get(SaleOrder, order_id)
        assert order.total_price_l1 == qty * 101
        assert order.tax_amount_l1 == qty
        assert order.items[0].unit_cost_l2 == 50
        assert order.items[0].gross_unit_price_l1 == 101
        assert Decimal(str(_ar(client, customer_id))) == qty * 101
        stock = db.query(Inventory).filter_by(product_id=product_id).one()
        assert stock.quantity_l4 == 200 - qty
        assert stock.total_value_l4 == (200 - qty) * 50
        moves = db.query(AccountMove).filter_by(source_id=order_id, source_type="sale_order").order_by(AccountMove.id).all()
        assert [bool(m.is_reversal) for m in moves] == [False] + [True, False] * (qty - 2)
        assert sum(m.quantity_l1 for m in db.query(StockMove).filter_by(product_id=product_id)
                   if m.source_type.startswith("sale_order")) == -qty


def test_reject_unsafe_changes_before_reposting(client, db):
    oid, pid, cid = _create(client)
    other, _ = api_create_customer(client, _h())
    url = f"/api/sales/{oid}"
    line = _line(pid)
    for patch, message in [
        ({"total_price": "100"}, "锁定"),
        ({"total_price": "100", "items": [line]}, "锁定"),
        ({"items": [dict(line, unit_price="100")]}, "不含税"),
        ({"items": [{"product_id": pid, "quantity": 1}]}, "含税成交单价"),
        ({"items": [line], "status": "cancelled"}, "状态"),
        ({"customer_id": other}, "客户"),
        ({"items": [line], "customer_id": other}, "客户"),
    ]:
        resp = client.put(url, headers=_h(), json=patch)
        assert resp.status_code in (409, 422) and message in resp.text, resp.text
    assert client.put(url, headers=_h(), json={"notes": "仅备注", "customer_id": cid}).status_code == 200
    db.expire_all()
    assert db.get(SaleOrder, oid).customer_id == cid
    assert db.get(SaleOrder, oid).notes == "仅备注"
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_receipt_reconciled_and_overpayment_rejected(client, db):
    from factories import api_create_bank_account
    oid, pid, cid = _create(client)
    bank, _ = api_create_bank_account(client, _h())
    receipt = client.post("/api/receipts", headers=_h(), json={
        "receipt_method": "company", "sale_order_id": oid, "amount": "202.00",
        "receipt_date": "2026-06-08", "bank_account_id": bank,
    })
    assert receipt.status_code == 200, receipt.text
    for qty, status in [(3, "partial"), (2, "paid"), (1, "paid")]:
        resp = client.put(f"/api/sales/{oid}", headers=_h(), json={
            "items": [_line(pid, qty)], "status": "completed"})
        if qty == 1:
            assert resp.status_code == 422 and "101.00" in resp.text, resp.text
        else:
            assert resp.status_code == 200, resp.text
        db.expire_all()
        assert db.get(SaleOrder, oid).payment_status == status
        residuals = db.query(AccountMoveLine.amount_residual_l2).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).filter(LedgerAccount.code == ACCOUNTS_RECEIVABLE,
                 AccountMoveLine.partner_id == cid).all()
        assert sorted(value for value, in residuals if value != 0) == ([101] if qty == 3 else [])
        assert Decimal(str(_ar(client, cid))) == (101 if qty == 3 else 0)
        assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 200 - max(2, qty)


def test_closed_period_rejects_lines_only(client, db):
    from datetime import date
    from models_finance import AccountPeriod
    from services.accounting_periods import get_ledger
    oid, pid, _ = _create(client)
    db.add(AccountPeriod(ledger_id=get_ledger(db, get_account_id()).id, state="closed",
                         date_start=date(2026, 6, 1), date_end=date(2026, 6, 30)))
    db.commit()
    resp = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(pid)]})
    assert "PERIOD_CLOSED" in resp.text, resp.text
    assert "月结" in client.get(f"/api/sales/{oid}/edit", headers=_h()).json()["line_lock_reason"]
    assert client.put(f"/api/sales/{oid}", headers=_h(), json={"notes": "月结"}).status_code == 200


def test_return_blocks_edit(client):
    oid, pid, _ = _create(client)
    ret = client.post(f"/api/sales/{oid}/return", headers=_h(), json={
        "return_date": "2026-06-09", "items": [{"product_id": pid, "quantity": 1}]})
    assert ret.status_code == 200, ret.text
    resp = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(pid)]})
    assert resp.status_code == 422 and "退货" in resp.text, resp.text


def test_link_existing_locks_sale_and_preserves_notes_access(client, db):
    oid, pid, cid = _create(client)
    order = db.get(SaleOrder, oid)
    customer = order.customer.name
    response = client.post("/api/invoices/quick", headers=_h(), json={
        "certification_status": "n_a", "is_red_invoice": False, "invoice_no": uuid.uuid4().hex,
        "direction": "out", "invoice_type": "ordinary", "amount_with_tax": "202.00",
        "tax_rate": "0.01", "tax_amount": "2.00", "counterparty_name": customer,
        "seller_name": "本公司", "buyer_name": customer, "issue_date": "2026-06-15",
        "business_date": "2026-06-15", "sale_order_action": "link_existing",
        "related_order_id": oid, "related_order_type": "sale_order",
        "items": [{"product_id": pid, "quantity": 2, "unit_price": "100",
                   "tax_rate": "0.01", "tax_amount": "2.00", "amount_with_tax": "202.00"}],
    })
    assert response.status_code == 200, response.text
    url = f"/api/sales/{oid}"
    result = client.put(url, headers=_h(), json={"items": [_line(pid)]})
    assert result.status_code == 409 and result.json()["error"]["code"] == "ORDER_ITEMS_FOLLOW_INVOICE"
    assert client.put(url, headers=_h(), json={"notes": "检查", "image_url": "a.jpg"}).status_code == 200
    db.expire_all()
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_unknown_origin_cannot_be_edited(client, db):
    oid, pid, _ = _create(client)
    for source in ("invoice", None):
        db.get(SaleOrder, oid).source_type = source
        db.commit()
        response = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(pid)]})
        assert response.status_code == 422 and "来源" in response.text, response.text


def test_insufficient_inventory_rolls_back_reversal(client, db):
    oid, pid, cid = _create(client)
    resp = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(pid, 201)]})
    assert resp.status_code in (409, 422) and "库存" in resp.text, resp.text
    db.expire_all()
    assert db.get(SaleOrder, oid).items[0].quantity_l1 == 2
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_edit_matches_direct_sale_at_rounding_boundary(client, db):
    oid, pid, cid = _create(client)
    items = [_line(pid, 5, "226.00")]
    edited = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": items})
    assert edited.status_code == 200, edited.text
    assert Decimal(str(_ar(client, cid))) == 1130
    direct = client.post("/api/sales/no-invoice", headers=_h(), json={
        "items": items, "business_date": "2026-06-05", "customer_id": cid,
        "payment_status": "unpaid", "idempotency_key": uuid.uuid4().hex})
    assert direct.status_code == 200, direct.text
    db.expire_all()
    for sale_id in (oid, direct.json()["data"]["sale_id"]):
        order = db.get(SaleOrder, sale_id)
        assert order.total_price_l1 == 1130
        assert order.tax_amount_l1 == Decimal("11.19")
        assert order.items[0].total_price_l1 == Decimal("1118.81")
        assert order.items[0].unit_cost_l2 == 50
        assert order.items[0].gross_unit_price_l1 == 226
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 190
    assert Decimal(str(_ar(client, cid))) == 2260


def test_cancelled_sale_cannot_be_reactivated_by_edit(client, db):
    oid, pid, cid = _create(client)
    url = f"/api/sales/{oid}"
    assert client.post(url + "/cancel", headers=_h()).status_code == 200
    result = client.put(url, headers=_h(), json={"items": [_line(pid)], "status": "completed"})
    assert result.status_code == 422 and "状态" in result.text
    other, _ = api_create_customer(client, _h())
    assert client.put(url, headers=_h(), json={"customer_id": other}).status_code == 422
    db.expire_all()
    options = client.get(url + "/edit", headers=_h())
    assert options.status_code == 200 and options.json()["customer_locked"] is True
    assert db.get(SaleOrder, oid).status == "cancelled"
    assert db.get(SaleOrder, oid).customer_id == cid
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 200
    assert Decimal(str(_ar(client, cid))) == 0


def test_tax_rate_selector_follows_sale_date(client, db):
    from factories import add_confirmed_identity_baseline
    from models import Account
    from tests.integration.test_no_invoice_sale import _post_no_invoice_sale

    account = db.get(Account, get_account_id())
    account.taxpayer_type_l3 = "general"
    add_confirmed_identity_baseline(db, get_account_id(), taxpayer_type="general")
    db.commit()
    pid = _seed_stock(client)
    response = _post_no_invoice_sale(client, items=[_line(pid, 1, "113")], tax_rate="0.13")
    assert response.status_code == 200, response.text
    oid = response.json()["data"]["sale_id"]
    db.expire_all()
    db.get(Account, get_account_id()).taxpayer_type_l3 = "small_scale"
    db.commit()
    options = client.get(f"/api/sales/{oid}/edit", headers=_h())
    assert options.status_code == 200, options.text
    assert options.json()["requires_tax_rate"] is True
    assert not options.json()["line_lock_reason"]
    new_pid = _seed_stock(client)
    missing = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(new_pid, 2, "113")]})
    assert missing.status_code == 422 and "税率" in missing.text, missing.text
    result = client.put(f"/api/sales/{oid}", headers=_h(), json={
        "items": [dict(_line(new_pid, 2, "113"), tax_rate="0.13")]})
    assert result.status_code == 200, result.text
    db.expire_all()
    assert db.get(SaleOrder, oid).tax_amount_l1 == 26
