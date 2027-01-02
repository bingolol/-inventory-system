"""A legitimate zero VAT line is not a physical balance UPDATE."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

import models
from account_codes import ACCOUNTS_RECEIVABLE, MAIN_BUSINESS_INCOME, VAT_SMALL_SCALE
from engine_ledger import LedgerEngine
from factories import api_create_customer, api_create_product
from helpers import get_entity_id, make_headers
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount,
    LedgerAccountBalance, VoucherSequence,
)
from finance_integration import get_existing_ledger_id
from operation_result import EntityType

D = Decimal
HEADERS = make_headers(operator="user", account_id=1)
DAY = date(2026, 9, 10)


def _sale_payload(client, rate, tax):
    tag = uuid4().hex[:12].upper()
    customer_name = f"合成零税测试客户-{tag}"
    customer_id, _ = api_create_customer(client, HEADERS, name=customer_name)
    product_id, _ = api_create_product(client, HEADERS, track_inventory=False,
                                       name=f"合成服务-{tag}")
    return {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": f"INV-ZERO-{tag}", "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": str(D("20.00") + tax), "tax_rate": str(rate),
        "tax_amount": str(tax), "counterparty_name": customer_name,
        "partner_id": customer_id, "seller_name": "合成账本", "buyer_name": customer_name,
        "issue_date": DAY.isoformat(), "business_date": DAY.isoformat(),
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "20.00",
                   "tax_rate": str(rate), "tax_amount": str(tax),
                   "amount_with_tax": str(D("20.00") + tax)}],
    }


def _balances(db):
    db.expire_all()
    ledger_id = get_existing_ledger_id(db, 1)
    assert ledger_id is not None
    rows = db.query(LedgerAccount.code, LedgerAccountBalance.balance_l4,
                    LedgerAccountBalance.debit_total_l4, LedgerAccountBalance.credit_total_l4).select_from(
        LedgerAccountBalance).join(LedgerAccount, LedgerAccount.id == LedgerAccountBalance.ledger_account_id).filter(
        LedgerAccount.ledger_id == ledger_id).all()
    return {row.code: (row.balance_l4, row.debit_total_l4, row.credit_total_l4) for row in rows}


def _business_snapshot(db):
    db.expire_all()
    tracked = (models.Invoice, models.InvoiceItem, models.SaleOrder, models.SaleItem,
               models.StockMove, models.Inventory, models.DocumentSequence, models.BankTransaction,
               AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance,
               VoucherSequence)
    return {
        model.__tablename__: tuple(deepcopy(tuple(getattr(row, c.key) for c in model.__table__.columns))
                                   for row in db.query(model).order_by(*model.__table__.primary_key.columns).all())
        for model in tracked
    }


@pytest.mark.parametrize(("rate", "tax"), [
    pytest.param(D("0"), D("0"), id="zero-tax"),
    pytest.param(D("0.01"), D("0.20"), id="nonzero-tax"),
])
def test_service_sale_vat_amount_and_actual_balance(client, db, rate, tax):
    payload = _sale_payload(client, rate, tax)
    before = _balances(db)
    before_moves = db.query(AccountMove).count()
    db.rollback()
    response = client.post("/api/invoices/quick", headers=HEADERS, json=payload)
    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.query(models.Invoice).filter_by(
        account_id=1, id=get_entity_id(response.json()), invoice_no=payload["invoice_no"]).one()
    assert (invoice.amount_without_tax_l1, invoice.tax_amount_l1, invoice.amount_with_tax_l1) == (
        D("20"), tax, D("20") + tax)
    item = db.query(models.InvoiceItem).filter_by(invoice_id=invoice.id).one()
    assert (item.total_price_l1, item.tax_amount_l1, item.amount_with_tax_l1) == (
        D("20"), tax, D("20") + tax)
    order = db.query(models.SaleOrder).filter_by(account_id=1, id=invoice.related_order_id,
                                                source_invoice_id=invoice.id).one()
    assert order.tax_amount_l1 == tax and order.total_price_l1 == D("20") + tax
    ledger_id = get_existing_ledger_id(db, 1)
    assert ledger_id is not None
    voucher = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type=EntityType.SALE_ORDER.value, source_id=order.id,
        state="posted", is_reversal=False).one()
    assert voucher.date_l1 == DAY
    assert db.query(AccountMove).count() == before_moves + 1
    lines = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).select_from(
        AccountMoveLine).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == ledger_id).all()
    assert len(lines) == 3
    assert {code: (debit, credit) for code, debit, credit in lines} == {
        ACCOUNTS_RECEIVABLE: (D("20") + tax, D("0")),
        MAIN_BUSINESS_INCOME: (D("0"), D("20")),
        VAT_SMALL_SCALE: (D("0"), tax),
    }
    after = _balances(db)
    assert set(before) == set(after)
    expected = dict(before)
    expected[ACCOUNTS_RECEIVABLE] = tuple(a + b for a, b in zip(
        before[ACCOUNTS_RECEIVABLE], (D("20") + tax, D("20") + tax, D("0"))))
    expected[MAIN_BUSINESS_INCOME] = tuple(a + b for a, b in zip(
        before[MAIN_BUSINESS_INCOME], (-D("20"), D("0"), D("20"))))
    expected[VAT_SMALL_SCALE] = tuple(a + b for a, b in zip(
        before[VAT_SMALL_SCALE], (-tax, D("0"), tax)))
    assert after == expected
    assert db.query(models.StockMove).filter_by(
        account_id=1, source_type=EntityType.SALE_ORDER.value, source_id=order.id).count() == 0


@pytest.mark.parametrize(("rate", "tax", "fault", "rule"), [
    pytest.param(D("0"), D("0"), "write-zero", "UNDECLARED_OR_AMBIGUOUS_EFFECT", id="zero-extra-write"),
    pytest.param(D("0.01"), D("0.20"), "omit-positive", "EFFECT_CARDINALITY", id="nonzero-omitted"),
])
def test_service_sale_wrong_physical_vat_effect_rolls_back(client, db, monkeypatch, rate, tax, fault, rule):
    """Mutate only the actual synthetic ledger cache operation; do not patch the guard."""
    payload = _sale_payload(client, rate, tax)
    before = _business_snapshot(db)
    db.rollback()
    original = LedgerEngine.update_balance
    reached = []

    def faulty_update(engine, line):
        account = engine.db.query(LedgerAccount).filter_by(id=line.ledger_account_id).one()
        if account.code != VAT_SMALL_SCALE:
            return original(engine, line)
        reached.append((line.debit_l2, line.credit_l2))
        if fault == "omit-positive":
            assert line.credit_l2 == tax and tax > 0
            return None
        assert fault == "write-zero" and line.debit_l2 == line.credit_l2 == tax == 0
        original(engine, line)
        row = engine.db.query(LedgerAccountBalance).filter_by(ledger_account_id=account.id).one()
        # A real extra financial write, not an invented observation record.
        row.balance_l4 -= D("1")
        row.credit_total_l4 += D("1")
        engine.db.flush()
        return None

    monkeypatch.setattr(LedgerEngine, "update_balance", faulty_update)
    response = client.post("/api/invoices/quick", headers=HEADERS, json=payload)
    assert reached == [(D("0"), tax)]
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "RULE_VIOLATION"
    assert error["data"]["stage"] == "pre_commit"
    assert any(problem["rule_id"] == rule and problem["field"] == "ledger_account_balances"
               for problem in error["data"]["violations"]), error
    assert _business_snapshot(db) == before
