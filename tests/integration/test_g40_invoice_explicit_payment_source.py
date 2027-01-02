"""Explicit new-purchase money facts; nonpayment invoice entries remain legal."""
from dataclasses import replace
from decimal import Decimal

import pytest

import models
from commands.orders._invoice_impact import validate_create_invoice
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from schemas.invoice import InvoiceCreate, InvoiceQuickCreate
from commands.invoice_entry import build_invoice_command, build_quick_invoice_command
from tests.integration.test_invoice_entry_parity import (
    _body, _product, _real_invoice_sources as _real_invoice_sources,
)
from tests.integration.test_purchase_invoice_discrepancy_316 import (
    _post_invoice_link_existing, _post_no_invoice, _supplier,
)
from tests.integration.test_red_invoice_lines import _purchase_invoice, _post_red, _red_items


def _snapshot(db):
    db.rollback()
    return {
        model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
        for model in (models.Invoice, models.InvoiceItem, models.PurchaseOrder,
                      models.SaleOrder, models.StockMove, models.Inventory,
                      models.PersonalAdvance, models.Payment, models.Receipt,
                      models.BankTransaction, AccountMove, AccountMoveLine)
    }


def _build_quick(body):
    payload = InvoiceQuickCreate.model_validate(body)
    return build_quick_invoice_command(payload, account_id=get_account_id(), operator="fixture-actor")


def _build_ordinary(body):
    amounts = {"amount_without_tax": Decimal(str(body["amount_with_tax"])) - Decimal(str(body["tax_amount"]))}
    payload = InvoiceCreate.model_validate({**body, **amounts})
    return build_invoice_command(payload, account_id=get_account_id(), operator="fixture-actor",
                                 items=[item.model_dump() for item in payload.items])


def test_missing_purchase_method_direct_builders_and_http_reject_without_write(client, db):
    product = _product(client)
    body = _body(product, "in")
    before = _snapshot(db)
    body.pop("payment_method")
    for builder in (_build_quick, _build_ordinary):
        with pytest.raises(BusinessError) as exc:
            builder(body)
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == "payment_method"
    response = client.post("/api/invoices/quick", json=body, headers=make_headers())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value
    assert _snapshot(db) == before


def test_actual_command_validation_requires_purchase_method_before_writing(client, db):
    product = _product(client)
    body = _body(product, "in")
    before = _snapshot(db)
    valid = _build_quick(body)
    # Direct actual command validation cannot turn a caller-provided absent
    # method into a company purchase; even a genuine invoice/partner is not
    # a source for this missing financial fact.
    for method, code in ((None, ErrorCode.TRUTH_SOURCE_FIELD_MISSING),
                         ("", ErrorCode.TRUTH_SOURCE_FIELD_MISSING),
                         ("unknown", ErrorCode.VALIDATION_ERROR)):
        with pytest.raises(BusinessError) as exc:
            validate_create_invoice(replace(valid, payment_method=method), db)
        assert exc.value.code == code
        assert _snapshot(db) == before


@pytest.mark.parametrize("method", ["company", "private_advance"])
def test_actual_purchase_uses_explicit_company_or_private_advance(client, db, method):
    product = _product(client)
    body = _body(product, "in", payment_method=method)
    if method == "private_advance":
        body.update(advancer_name="合成实际垫付人", advance_date="2026-09-30")
    assert _build_quick(body).payment_method == method
    assert _build_ordinary(body).payment_method == method
    response = client.post("/api/invoices/quick", json=body, headers=make_headers())
    assert response.status_code == 200, response.text
    db.rollback()
    order = db.query(models.PurchaseOrder).filter_by(account_id=get_account_id()).one()
    assert order.payment_method == method
    invoice = db.query(models.Invoice).filter_by(account_id=get_account_id(),
                                               invoice_no=body["invoice_no"]).one()
    assert invoice.related_order_id == order.id
    move = db.query(AccountMove).filter_by(source_type="purchase_order", source_id=order.id,
                                          is_reversal=False).one()
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    assert sum((d for _, d, _ in rows), Decimal("0")) == Decimal("1010")
    liability = "2202" if method == "company" else "2241"
    assert (liability, Decimal("0"), Decimal("1010")) in rows
    assert not any(code == ("2241" if method == "company" else "2202") for code, _, _ in rows)
    advances = db.query(models.PersonalAdvance).filter_by(account_id=get_account_id()).all()
    if method == "private_advance":
        assert len(advances) == 1 and advances[0].advancer_name == body["advancer_name"]
    else:
        assert not advances


def test_sales_invoice_preserves_absence_of_new_payment_fact(client, db):
    body = _body(_product(client), "out")
    body.pop("payment_method")
    assert _build_quick(body).payment_method is None
    assert _build_ordinary(body).payment_method is None
    response = client.post("/api/invoices/quick", json=body, headers=make_headers())
    assert response.status_code == 200, response.text
    db.rollback()
    invoice = db.query(models.Invoice).filter_by(invoice_no=body["invoice_no"]).one()
    assert invoice.related_order_type == "sale_order"
    assert db.query(models.Payment).count() == db.query(models.PersonalAdvance).count() == 0


def test_red_invoice_without_new_payment_method_only_registers_evidence(client, db):
    original, _ = _purchase_invoice(client, db, quantities=(1,), tax_rate="0.01", invoice_type="ordinary")
    before = _snapshot(db)
    items = _red_items(original, [(0, 1, "-100.00", "-1.00", "-101.00")])
    resp = _post_red(client, original, items, change_type="return", change_date="2026-06-20",
                     tax_rate="0.01")
    assert resp.status_code == 200, resp.text
    db.rollback()
    red = db.query(models.Invoice).filter_by(related_original_invoice_id=original.id).one()
    assert red.is_red_invoice
    after = _snapshot(db)
    assert len(after["invoices"]) == len(before["invoices"]) + 1
    assert all(after[name] == before[name] for name in before
               if name not in {"invoices", "invoice_items"})


def test_link_existing_purchase_without_new_payment_method_does_not_post_again(client, db):
    supplier_id, name = _supplier(client)
    product = _product(client)
    purchased = _post_no_invoice(client, supplier_id=supplier_id,
                                 items=[{"product_id": product, "quantity": 10, "unit_price": "100"}])
    assert purchased.status_code == 200, purchased.text
    order_id = purchased.json()["data"]["purchase_id"]
    before = _snapshot(db)
    linked = _post_invoice_link_existing(client, counterparty_name=name, product_id=product,
                                        unit_price="100", related_order_id=order_id)
    assert linked.status_code == 200, linked.text
    db.rollback()
    invoice = db.query(models.Invoice).filter_by(related_order_id=order_id,
                                               related_order_type="purchase_order").one()
    assert invoice is not None
    after = _snapshot(db)
    assert len(after["invoices"]) == len(before["invoices"]) + 1
    assert all(after[name] == before[name] for name in before
               if name not in {"invoices", "invoice_items"})
