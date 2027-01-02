"""Actual result proof for an invoice-driven personal advance, on an isolated synthetic ledger."""
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

import models
from factories import api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

pytestmark = pytest.mark.integration


def _key(prefix):
    return f"{prefix}-{uuid4().hex}"


def _physical(engine):
    with engine.connect() as conn:
        names = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")).scalars().all()
        return tuple((name, tuple(sorted((tuple(row) for row in conn.execute(
            text('SELECT * FROM "' + name.replace('"', '""') + '"'))), key=repr))) for name in names)


def _snapshot(db):
    db.rollback()
    db.expire_all()
    return _physical(db.get_bind())


def _lines(db, move):
    return {account.code: line.debit_l2-line.credit_l2 for line, account in db.query(
        AccountMoveLine, LedgerAccount).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
            AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == move.ledger_id)}


def _voucher(db, aid, kind, identity):
    return db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, aid), source_type=kind,
        source_id=identity, state="posted", is_reversal=False).one()


def _purchase(client, db, method):
    aid = get_account_id()
    h = make_headers(account_id=aid)
    sid, _ = api_create_supplier(client, h, name=_key("合成供应商"))
    supplier = db.get(models.Supplier, sid)
    pid, _ = api_create_product(client, h, track_inventory=True)
    payload = {
        "invoice_no": _key("SOURCE-BLUE"), "direction": "in", "invoice_type": "ordinary",
        "tax_rate": "0.00", "tax_amount": "0.00", "amount_with_tax": "100.00",
        "counterparty_name": supplier.name, "seller_name": supplier.name, "buyer_name": db.get(models.Account, aid).name,
        "issue_date": "2026-06-01", "business_date": "2026-06-01", "is_red_invoice": False,
        "certification_status": "n_a", "purchase_order_action": "auto_create",
        "payment_method": method, "purpose": "resale", "partner_id": sid,
        "items": [{"product_id": pid, "quantity": 4, "unit_price": "25.00",
                   "tax_rate": "0.00", "tax_amount": "0.00", "amount_with_tax": "100.00"}]}
    if method == "private_advance":
        payload.update(advancer_name="具体合成垫付人", advance_date="2026-06-01")
    before = _snapshot(db)
    result = client.post("/api/invoices/quick", headers=h, json=payload)
    if result.status_code != 200:
        assert _snapshot(db) == before, result.text
    assert result.status_code == 200, result.text
    db.expire_all()
    blue = db.get(models.Invoice, get_entity_id(result.json()))
    order = db.get(models.PurchaseOrder, blue.related_order_id)
    assert blue.related_order_type == "purchase_order" and order.source_invoice_id == blue.id
    assert order.account_id == aid and order.supplier_id == sid and order.total_price_l1 == 100
    assert order.payment_method == method
    assert order.payment_status == ("paid" if method == "private_advance" else "unpaid")
    original = _voucher(db, aid, "purchase_order", order.id)
    debit = "2241" if method == "private_advance" else "2202"
    assert original.date_l1.isoformat() == "2026-06-01"
    assert _lines(db, original) == {"1405": Decimal(100), debit: Decimal(-100)}
    stock = db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert stock.quantity_l4 == 4 and stock.total_value_l4 == 100
    advance = db.query(models.PersonalAdvance).filter_by(
        account_id=aid, settled_entity_type="purchase_order", settled_entity_id=order.id).one_or_none()
    if method == "private_advance":
        assert advance is not None and advance.advancer_name == payload["advancer_name"]
        assert advance.advance_date_l1.date().isoformat() == "2026-06-01"
        assert advance.amount_l1 is None and advance.amount_l2 == 100 and advance.debit_account_code == "1405"
        assert not db.query(AccountMove).filter_by(
            ledger_id=original.ledger_id, source_type="personal_advance", source_id=advance.id).count()
    else:
        assert advance is None
    return h, blue, order, pid, original, advance


def test_private_invoice_purchase_actual_linked_advance_proof(client, db, fresh_tables):
    _, blue, order, pid, original, advance = _purchase(client, db, "private_advance")
    assert advance.amount_l2 == order.total_price_l1 == blue.amount_with_tax_l1 == Decimal(100)
    assert original.source_id == order.id and original.ledger_id == get_existing_ledger_id(db, order.account_id)
    assert advance.paid_amount_l4 == 0 and advance.repayment_status == "unpaid"
    assert db.query(models.BankTransaction).filter_by(account_id=order.account_id).count() == 0
    stock = db.query(models.Inventory).filter_by(account_id=order.account_id, product_id=pid).one()
    assert stock.quantity_l4 == 4 and stock.total_value_l4 == Decimal(100)
