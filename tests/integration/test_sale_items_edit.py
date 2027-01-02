"""已确认的销售单不能改写，删除重录保持库存、凭证和往来一致。"""
import uuid
from datetime import datetime
from decimal import Decimal

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from finance_integration import get_existing_ledger_id
from models import Inventory, Invoice, SaleOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, SaleReturn
from account_codes import ACCOUNTS_RECEIVABLE
from tests.integration.test_red_invoice_lines import _business_rows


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


def test_posted_edit_rejected_without_reposting_sale(client, db):
    order_id, product_id, customer_id = _create(client)
    before = _business_rows(db)
    for qty in (3, 4):
        result = client.put(f"/api/sales/{order_id}", headers=_h(),
                            json={"items": [_line(product_id, qty)]})
        assert result.status_code == 409, result.text
        assert result.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _business_rows(db) == before
        db.expire_all()
        order = db.get(SaleOrder, order_id)
        assert order.total_price_l1 == 202
        assert order.tax_amount_l1 == 2
        assert order.items[0].unit_cost_l2 == 50
        assert order.items[0].gross_unit_price_l1 == 101
        assert Decimal(str(_ar(client, customer_id))) == 202
        stock = db.query(Inventory).filter_by(product_id=product_id).one()
        assert stock.quantity_l4 == 200 - 2
        assert stock.total_value_l4 == (200 - 2) * 50
        moves = db.query(AccountMove).filter_by(source_id=order_id, source_type="sale_order").order_by(AccountMove.id).all()
        assert [bool(m.is_reversal) for m in moves] == [False]
        assert sum(m.quantity_l1 for m in db.query(StockMove).filter_by(product_id=product_id)
                   if m.source_type.startswith("sale_order")) == -2


def test_reject_unsafe_changes_without_reposting(client, db):
    oid, pid, cid = _create(client)
    other, _ = api_create_customer(client, _h())
    url = f"/api/sales/{oid}"
    line = _line(pid)
    before = _business_rows(db)
    original = db.get(SaleOrder, oid)
    assert original.status == "completed" and original.customer_id == cid
    options = client.get(url + "/edit", headers=_h())
    assert options.status_code == 200
    assert options.json()["customer_locked"] is True and options.json()["can_edit"] is False
    # The common posted-document lock takes precedence over the individual
    # field/line/status guards. Pin the real error for each original request.
    for patch, status, code in [
        ({"total_price": "100"}, 422, "SALE_TOTAL_LOCK_UNSUPPORTED"),
        ({"total_price": "100", "items": [line]}, 409, "ORDER_NOT_EDITABLE"),
        ({"items": [dict(line, unit_price="100")]}, 409, "ORDER_NOT_EDITABLE"),
        ({"items": [{"product_id": pid, "quantity": 1}]}, 409, "ORDER_NOT_EDITABLE"),
        ({"items": [line], "status": "cancelled"}, 409, "ORDER_NOT_EDITABLE"),
        ({"customer_id": other}, 409, "ORDER_NOT_EDITABLE"),
        ({"items": [line], "customer_id": other}, 409, "ORDER_NOT_EDITABLE"),
        ({"notes": "仅备注", "customer_id": cid}, 409, "ORDER_NOT_EDITABLE"),
    ]:
        resp = client.put(url, headers=_h(), json=patch)
        assert resp.status_code == status, resp.text
        assert resp.json()["error"]["code"] == code, resp.text
        assert _business_rows(db) == before, resp.text
    db.expire_all()
    assert db.get(SaleOrder, oid).customer_id == cid
    assert db.get(SaleOrder, oid).notes != "仅备注"
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_unposted_sale_draft_reaches_specific_edit_guards(client, db):
    """Same unsafe fields on a known, authorized, otherwise-editable historic draft."""
    from tests.integration.test_order_http_batch_contract_0e import _draft

    oid, pid, _ = _draft(db, client, "sales")
    other, _ = api_create_customer(client, _h())
    url = f"/api/sales/{oid}"
    valid = client.put(url, headers=_h(), json={
        "items": [_line(pid, 2)], "customer_id": other, "notes": "真实草稿",
    })
    assert valid.status_code == 200, valid.text
    db.expire_all()
    draft = db.get(SaleOrder, oid)
    assert draft.status == "pending" and draft.source_type == "no_invoice"
    assert draft.customer_id == other and draft.total_price_l1 == 202 and draft.tax_amount_l1 == 2
    assert db.query(AccountMove).filter_by(source_type="sale_order", source_id=oid).count() == 0
    before = _business_rows(db)
    for payload, code in [
        ({"total_price": "100", "items": [_line(pid)]}, "SALE_TOTAL_LOCK_UNSUPPORTED"),
        ({"items": [dict(_line(pid), unit_price="100")]}, "VALIDATION_ERROR"),
        ({"items": [{"product_id": pid, "quantity": 1}]}, "TRUTH_SOURCE_FIELD_MISSING"),
        ({"items": [_line(pid)], "status": "completed"}, "SALE_EDIT_STATUS_CONFLICT"),
    ]:
        rejected = client.put(url, headers=_h(), json=payload)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == code, rejected.text
        assert _business_rows(db) == before, rejected.text


def test_receipt_reconciled_and_overpayment_rejected(client, db):
    from factories import api_create_bank_account
    oid, pid, cid = _create(client)
    bank, _ = api_create_bank_account(client, _h())
    receipt = client.post("/api/receipts", headers=_h(), json={
        "receipt_method": "company", "sale_order_id": oid, "amount": "202.00",
        "receipt_date": "2026-06-08", "bank_account_id": bank,
    })
    assert receipt.status_code == 200, receipt.text
    before = _business_rows(db)
    for qty in (3, 2, 1):
        resp = client.put(f"/api/sales/{oid}", headers=_h(), json={
            "items": [_line(pid, qty)], "status": "completed"})
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _business_rows(db) == before
        db.expire_all()
        assert db.get(SaleOrder, oid).payment_status == "paid"
        residuals = db.query(AccountMoveLine.amount_residual_l2).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).filter(LedgerAccount.code == ACCOUNTS_RECEIVABLE,
                 AccountMoveLine.partner_id == cid).all()
        assert sorted(value for value, in residuals if value != 0) == []
        assert Decimal(str(_ar(client, cid))) == 0
        assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198


def test_closed_period_rejects_lines_and_notes(client, db):
    from datetime import date
    from models_finance import AccountPeriod
    from services.accounting_periods import get_ledger, is_period_closed
    from tests.integration.test_order_http_batch_contract_0e import _draft

    # Keep the genuine posted sale as a separate lock-control, and create a
    # known unposted draft that demonstrably reaches the actual period gate.
    posted_id, posted_pid, _ = _create(client)
    draft_id, draft_pid, _ = _draft(db, client, "sales")
    url = f"/api/sales/{draft_id}"
    assert not is_period_closed(db, get_account_id(), date(2026, 6, 5))
    before_open = client.get(url + "/edit", headers=_h())
    assert before_open.status_code == 200 and before_open.json()["can_edit"] is True
    opened = client.put(url, headers=_h(), json={"items": [_line(draft_pid, 2)], "notes": "开放期已编辑"})
    assert opened.status_code == 200, opened.text
    db.expire_all()
    draft = db.get(SaleOrder, draft_id)
    assert draft.status == "pending" and draft.total_price_l1 == 202
    assert draft.notes == "开放期已编辑"
    ledger = get_ledger(db, get_account_id())
    assert db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="sale_order",
                                          source_id=draft_id).count() == 0
    # Fixture-only historical period closure on the real owned test ledger.
    # No simulated permission flags; both subsequent edits are actual HTTP.
    db.add(AccountPeriod(ledger_id=ledger.id, state="closed", name="2026-06",
                         date_start=date(2026, 6, 1), date_end=date(2026, 6, 30)))
    db.commit()
    assert is_period_closed(db, get_account_id(), date(2026, 6, 5))
    before = _business_rows(db)
    closed = client.get(url + "/edit", headers=_h())
    assert closed.status_code == 200, closed.text
    assert closed.json()["can_edit"] is False and "月结" in closed.json()["line_lock_reason"]
    for payload, command in [
        ({"items": [_line(draft_pid, 3)]}, "UpdateOrderItems"),
        ({"notes": "月结"}, "UpdateOrderFields"),
    ]:
        resp = client.put(url, headers=_h(), json=payload)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "PERIOD_CLOSED", resp.text
        assert error["data"]["period"] == "2026-06" and error["data"]["command"] == command
        assert _business_rows(db) == before
    posted = f"/api/sales/{posted_id}"
    assert "月结" in client.get(posted + "/edit", headers=_h()).json()["line_lock_reason"]
    for payload in ({"items": [_line(posted_pid)]}, {"notes": "月结"}):
        resp = client.put(posted, headers=_h(), json=payload)
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "ORDER_NOT_EDITABLE", resp.text
        assert _business_rows(db) == before
    assert db.get(SaleOrder, draft_id).notes == "开放期已编辑"
    assert db.get(SaleOrder, posted_id).status == "completed"


def test_return_blocks_edit(client, db):
    oid, pid, cid = _create(client)
    url = f"/api/sales/{oid}"
    before_missing = _business_rows(db)
    request = {"return_date": "2026-06-09", "reason": "合成原单部分退货",
               "items": [{"product_id": pid, "quantity": 1}]}
    missing = client.post(url + "/return", headers=_h(), json=request)
    assert missing.status_code == 422, missing.text
    assert missing.json()["error"]["code"] == "VALIDATION_ERROR"
    assert missing.json()["error"]["data"]["field"] == "idempotency_key"
    assert _business_rows(db) == before_missing
    request["idempotency_key"] = uuid.uuid4().hex
    ret = client.post(url + "/return", headers=_h(), json=request)
    assert ret.status_code == 200, ret.text
    receipt = ret.json()["data"]["return_receipt"]
    assert receipt["order_id"] == oid and Decimal(receipt["total_with_tax"]) == 101
    db.expire_all()
    returned = db.get(SaleReturn, receipt["return_id"])
    assert returned.original_order_id == oid and returned.ledger_id == get_existing_ledger_id(db, get_account_id())
    assert returned.move_id == receipt["move_id"]
    voucher = db.get(AccountMove, returned.move_id)
    assert voucher.state == "posted" and voucher.source_type == "sale_return" and voucher.source_id == returned.id
    assert voucher.amount_total_l2 == Decimal("151.00")
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == returned.ledger_id).all()
    assert len(rows) == 5
    assert {code: (debit, credit) for code, debit, credit in rows} == {
        "6001": (Decimal("100.00"), Decimal(0)),
        "222103": (Decimal("1.00"), Decimal(0)),
        "1122": (Decimal(0), Decimal("101.00")),
        "1405": (Decimal("50.00"), Decimal(0)),
        "6401": (Decimal(0), Decimal("50.00")),
    }
    assert db.query(Inventory).filter_by(account_id=get_account_id(), product_id=pid).one().quantity_l4 == 199
    assert Decimal(str(_ar(client, cid))) == 101
    before = _business_rows(db)
    same = client.post(url + "/return", headers=_h(), json=request)
    assert same.status_code == 200 and same.json()["data"]["return_receipt"] == receipt, same.text
    assert same.json()["data"]["idempotent_replay"] is True
    assert _business_rows(db) == before
    options = client.get(url + "/edit", headers=_h())
    assert options.status_code == 200 and "退货" in options.json()["line_lock_reason"]
    resp = client.put(url, headers=_h(), json={"items": [_line(pid)]})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "ORDER_NOT_EDITABLE", resp.text
    assert _business_rows(db) == before
    original = db.get(SaleOrder, oid)
    assert original.status == "completed" and original.items[0].quantity_l1 == 2
    assert original.total_price_l1 == 202


def test_link_existing_locks_sale_including_notes(client, db):
    oid, pid, cid = _create(client)
    order = db.get(SaleOrder, oid)
    customer = order.customer.name
    before_link = dict(_business_rows(db))
    response = client.post("/api/invoices/quick", headers=_h(), json={
        "certification_status": "n_a", "is_red_invoice": False, "invoice_no": uuid.uuid4().hex,
        "direction": "out", "invoice_type": "ordinary", "amount_with_tax": "202.00",
        "tax_rate": "0.01", "tax_amount": "2.00", "counterparty_name": customer,
        "seller_name": "本公司", "buyer_name": customer, "issue_date": "2026-06-15",
        "business_date": "2026-06-05", "sale_order_action": "link_existing",
        "related_order_id": oid, "related_order_type": "sale_order",
        "items": [{"product_id": pid, "quantity": 2, "unit_price": "100",
                   "tax_rate": "0.01", "tax_amount": "2.00", "amount_with_tax": "202.00"}],
    })
    assert response.status_code == 200, response.text
    invoice = db.query(Invoice).filter_by(account_id=get_account_id(), related_order_id=oid,
                                         related_order_type="sale_order").one()
    assert invoice.amount_with_tax_l1 == 202 and invoice.tax_amount_l1 == 2
    assert invoice.items[0].product_id == pid
    before = _business_rows(db)
    after_link = dict(before)
    for table in ("account_moves", "account_move_lines", "stock_moves", "inventory", "receipts", "payments"):
        assert after_link[table] == before_link[table]
    url = f"/api/sales/{oid}"
    options = client.get(url + "/edit", headers=_h())
    assert options.status_code == 200
    assert options.json()["can_edit"] is False and "关联发票" in options.json()["line_lock_reason"]
    assert options.json()["customer_locked"] is True
    for payload in ({"items": [_line(pid)]}, {"notes": "检查", "image_url": "a.jpg"}):
        result = client.put(url, headers=_h(), json=payload)
        assert result.status_code == 409 and result.json()["error"]["code"] == "ORDER_NOT_EDITABLE", result.text
        assert _business_rows(db) == before
    db.expire_all()
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_unknown_origin_cannot_be_edited(client, db):
    pid = _seed_stock(client)
    cid, _ = api_create_customer(client, _h())
    # Deliberately incomplete historical fixture, not a permitted new posting.
    # The status-locked row and the otherwise editable draft both preserve
    # explicit unknown/invoice-only origin without inventing a source invoice.
    for source in ("invoice", None):
        for status, expected_status, code in (
            ("completed", 409, "ORDER_NOT_EDITABLE"),
            ("pending", 422, "SALE_SOURCE_UNVERIFIED"),
        ):
            order = SaleOrder(account_id=get_account_id(), customer_id=cid,
                              source_type=source, payment_status="unpaid",
                              order_type="retail", order_no=uuid.uuid4().hex[:16], status=status,
                              sale_date_l1=datetime(2026, 6, 5),
                              total_price_l1=Decimal(0), tax_amount_l1=Decimal(0),
                              has_invoice_l1=(source == "invoice"))
            db.add(order)
            db.commit()
            oid = order.id
            url = f"/api/sales/{oid}"
            before = _business_rows(db)
            edit = client.get(url + "/edit", headers=_h())
            assert edit.status_code == 200, edit.text
            assert "来源" in edit.json()["line_lock_reason"], edit.text
            response = client.put(url, headers=_h(), json={"items": [_line(pid)]})
            assert response.status_code == expected_status, response.text
            assert response.json()["error"]["code"] == code, response.text
            assert _business_rows(db) == before
            actual = db.get(SaleOrder, oid)
            assert actual.source_type == source and actual.status == status and actual.source_invoice_id is None


def test_increasing_quantity_never_reverses_original(client, db):
    oid, pid, cid = _create(client)
    resp = client.put(f"/api/sales/{oid}", headers=_h(), json={"items": [_line(pid, 201)]})
    assert resp.status_code == 409 and "ORDER_NOT_EDITABLE" in resp.text, resp.text
    db.expire_all()
    assert db.get(SaleOrder, oid).items[0].quantity_l1 == 2
    assert db.query(AccountMove).filter_by(source_id=oid, source_type="sale_order").count() == 1
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 198
    assert Decimal(str(_ar(client, cid))) == 202


def test_delete_and_reenter_sale_at_rounding_boundary(client, db):
    oid, pid, cid = _create(client)
    items = [_line(pid, 5, "226.00")]
    deleted = client.post(f"/api/sales/{oid}/cancel", headers=_h())
    assert deleted.status_code == 200, deleted.text
    assert Decimal(str(_ar(client, cid))) == 0
    direct = client.post("/api/sales/no-invoice", headers=_h(), json={
        "items": items, "business_date": "2026-06-05", "customer_id": cid,
        "payment_status": "unpaid", "idempotency_key": uuid.uuid4().hex})
    assert direct.status_code == 200, direct.text
    db.expire_all()
    original = db.get(SaleOrder, oid)
    assert original.status == "cancelled" and original.total_price_l1 == 202
    order = db.get(SaleOrder, direct.json()["data"]["sale_id"])
    assert order.id != oid
    assert order.total_price_l1 == 1130
    assert order.tax_amount_l1 == Decimal("11.19")
    assert order.items[0].total_price_l1 == Decimal("1118.81")
    assert order.items[0].unit_cost_l2 == 50
    assert order.items[0].gross_unit_price_l1 == 226
    assert db.query(Inventory).filter_by(product_id=pid).one().quantity_l4 == 195
    assert Decimal(str(_ar(client, cid))) == 1130


def test_cancelled_sale_cannot_be_reactivated_by_edit(client, db):
    oid, pid, cid = _create(client)
    url = f"/api/sales/{oid}"
    assert client.post(url + "/cancel", headers=_h()).status_code == 200
    other, _ = api_create_customer(client, _h())
    db.expire_all()
    original = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, get_account_id()),
                                               source_type="sale_order", source_id=oid, is_reversal=False).one()
    inverse = db.query(AccountMove).filter_by(reversed_entry_id=original.id, is_reversal=True, state="posted").one()
    assert inverse.ledger_id == original.ledger_id
    before = _business_rows(db)
    for payload in ({"items": [_line(pid)], "status": "completed"}, {"status": "completed"},
                    {"customer_id": other}):
        result = client.put(url, headers=_h(), json=payload)
        assert result.status_code == 409, result.text
        assert result.json()["error"]["code"] == "ORDER_NOT_EDITABLE", result.text
        assert _business_rows(db) == before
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
    from tests.integration.test_order_draft_boundary import _draft

    account = db.get(Account, get_account_id())
    account.taxpayer_type_l3 = "general"
    add_confirmed_identity_baseline(db, get_account_id(), taxpayer_type="general")
    db.commit()
    pid = _seed_stock(client)
    oid = _draft(db, "sales").id
    response = client.put(f"/api/sales/{oid}", headers=_h(), json={
        "items": [dict(_line(pid, 1, "113"), tax_rate="0.13")]})
    assert response.status_code == 200, response.text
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
