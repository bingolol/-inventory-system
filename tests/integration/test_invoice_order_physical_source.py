"""Invoice child contracts prove actual flushed records, not JSON/request echoes."""
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from models_finance import AccountMove, Ledger, LedgerAccount
from account_codes import INVENTORY_GOODS, RAW_MATERIALS
from test_support.auth import ensure_test_user, issue_test_token

pytestmark = pytest.mark.integration


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _setup(client, db, sale):
    admin = ensure_test_user(db, username="invoice-physical-source-admin")
    auth = {"Authorization": f"Bearer {issue_test_token(db, admin)}"}
    account = _ok(client.post("/api/accounts", headers=auth, json={
        "name": "发票源合成账", "code": "qa-" + uuid4().hex[:8], "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "employee_count": 1, "total_assets": 0,
    }))
    aid = account["id"]
    a = next(row for row in _ok(client.get("/api/accounts", headers=auth)) if row["id"] == aid)
    headers = {**auth, "X-Account-ID": str(aid), "X-Ledger-UID": a["ledger_uid"],
               "X-Ledger-Revision": str(a["lifecycle_revision"]), "X-Ledger-Grant": a["membership_generation"]}
    product = _ok(client.post("/api/products", headers=headers, json={
        "name": "合成维修服务" if sale else "合成实物零件", "sku": "T11",
        "min_stock": 0, "initial_stock": 0, "unit": "件", "purchase_price": 0,
        "sale_price": 100, "track_inventory": not sale, "category": "测试",
    }))
    partner = _ok(client.post("/api/customers" if sale else "/api/suppliers", headers=headers,
                              json={"name": "合成对方", "confirm_duplicate_name": True}))
    body = {
        "invoice_no": "QA11-" + uuid4().hex[:10], "direction": "out" if sale else "in",
        "invoice_type": "ordinary", "amount_with_tax": "1010.12", "tax_amount": "10.00",
        "tax_rate": "0.01", "counterparty_name": "合成对方", "partner_id": partner.get("id") or partner["entity_id"],
        "seller_name": "合成账" if sale else "合成对方", "buyer_name": "合成对方" if sale else "合成账",
        "issue_date": "2026-10-08", "business_date": "2026-09-30",
        "certification_status": "n_a", "is_red_invoice": False,
        "items": [{"product_id": product.get("id") or product["entity_id"],
                   "quantity": 1, "unit_price": "1000.123456", "tax_rate": "0.01",
                   "tax_amount": "10.00", "amount_with_tax": "1010.12"}],
    }
    if sale:
        body["sale_order_action"] = "auto_create"
    else:
        body.update(purchase_order_action="auto_create", payment_method="company", purpose="resale")
    return aid, headers, body


def _rows(db, aid, sale):
    db.expire_all()
    ledger = db.query(Ledger).join(models.Account, Ledger.account_uid == models.Account.ledger_uid).filter(
        models.Account.id == aid).one()
    invoice = db.query(models.Invoice).filter_by(account_id=aid).all()
    orders = db.query(models.SaleOrder if sale else models.PurchaseOrder).filter_by(account_id=aid).all()
    moves = db.query(AccountMove).filter_by(ledger_id=ledger.id).all()
    stock = db.query(models.StockMove).filter_by(account_id=aid).all()
    return invoice, orders, moves, stock


@pytest.mark.parametrize("endpoint", ["/api/invoices/quick", "/api/invoices"])
@pytest.mark.parametrize("sale,purpose", [(True, None), (False, "resale"), (False, "materials")])
def test_real_invoice_actual_source_precision_and_posted_child(client, db, fresh_tables, sale, purpose, endpoint):
    aid, headers, body = _setup(client, db, sale)
    if endpoint == "/api/invoices":
        body["amount_without_tax"] = "1000.12"
    if not sale:
        body["purpose"] = purpose
    result = _ok(client.post(endpoint, json=body, headers=headers))
    invoices, orders, moves, stock = _rows(db, aid, sale)
    assert len(invoices) == len(orders) == len(moves) == 1
    invoice, order, move = invoices[0], orders[0], moves[0]
    assert result["data"]["related_order_id"] == order.id
    assert invoice.related_order_id == order.id and order.source_invoice_id == invoice.id
    assert invoice.issue_date_l1.date().isoformat() == "2026-10-08"
    assert move.date_l1.isoformat() == "2026-09-30"
    assert invoice.amount_without_tax_l1 == Decimal("1000.12")
    assert order.total_price_l1 == invoice.amount_with_tax_l1 == Decimal("1010.12")
    assert order.tax_amount_l1 == invoice.tax_amount_l1 == Decimal("10.00")
    assert len(invoice.items) == len(order.items) == 1
    face, line = invoice.items[0], order.items[0]
    assert face.product_id == line.product_id and face.quantity_l1 == line.quantity_l1 == 1
    assert face.unit_price_l1 == line.unit_price_l1 == Decimal("1000.123456")
    assert face.tax_rate_l1 == line.tax_rate_l1 == Decimal("0.010")
    assert face.total_price_l1 == line.total_price_l1 == Decimal("1000.12")
    assert move.source_id == order.id and move.state == "posted"
    assert move.source_type == ("sale_order" if sale else "purchase_order")
    assert db.query(models.OperationLog).filter_by(
        account_id=aid, operation="create", entity_type="invoice", entity_id=invoice.id).count() == 1
    assert db.query(models.OperationLog).filter_by(
        account_id=aid, operation="create", entity_type=move.source_type, entity_id=order.id).count() == 1
    assert sum(row.debit_l2 for row in move.line_ids) == sum(row.credit_l2 for row in move.line_ids) == Decimal("1010.12")
    if sale:
        assert stock == []
    else:
        expected = RAW_MATERIALS if purpose == "materials" else INVENTORY_GOODS
        debits = [db.get(LedgerAccount, row.ledger_account_id).code for row in move.line_ids if row.debit_l2 > 0]
        assert any(code.startswith(expected) for code in debits), debits
        assert line.tax_amount_l1 == face.tax_amount_l1 == Decimal("10.00")
        assert line.amount_with_tax_l1 == face.amount_with_tax_l1 == Decimal("1010.12")
        assert len(stock) == 1 and stock[0].source_id == order.id and stock[0].quantity_l1 == 1


@pytest.mark.parametrize("sale,field,wrong", [
    (True, "unit_price_l1", Decimal("1000.123455")),  # one micro-unit, not a cent
    (True, "tax_rate_l1", Decimal("0.011")),
    (True, "quantity_l1", 2),
    (True, "header_tax", Decimal("10.01")),
    (False, "tax_amount_l1", Decimal("10.01")),
    (False, "amount_with_tax_l1", Decimal("1010.13")),
])
def test_mismatched_child_rejected_and_parent_rolled_back(client, db, fresh_tables, monkeypatch, sale, field, wrong):
    from commands.orders import _invoice_orders

    aid, headers, body = _setup(client, db, sale)
    original_dispatch = _invoice_orders.dispatch
    called = []

    def inject_wrong_child(cmd, session):
        assert type(cmd).__name__ == "CreateOrder"
        invoice = session.get(models.Invoice, cmd.source_invoice_id)
        assert invoice is not None and invoice.invoice_no == body["invoice_no"].upper()
        # Only alter a child command input, never the actual SQL original.
        # The physical source and all writes must still be independently checked.
        if field == "header_tax":
            assert cmd.tax_amount != wrong
            cmd.tax_amount = wrong
        else:
            assert cmd.items[0][field] != wrong
            cmd.items[0][field] = wrong
        called.append(invoice.id)
        return original_dispatch(cmd, session)

    monkeypatch.setattr(_invoice_orders, "dispatch", inject_wrong_child)
    rejected = client.post("/api/invoices/quick", json=body, headers=headers)
    assert len(called) == 1
    assert rejected.status_code == 422, rejected.text
    assert "不一致" in rejected.json()["error"]["message"]
    assert _rows(db, aid, sale) == ([], [], [], [])
    assert db.query(models.OperationLog).filter_by(account_id=aid,entity_type="invoice").count() == 0
