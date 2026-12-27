"""已确认单据不可覆盖。直接写数据库和正常业务请求走同一套隔离账本。"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from factories import api_create_customer, api_create_product, api_create_supplier
from tests.integration.test_cancel_cash_refund_476 import (
    H, _new_paid_purchase, _new_paid_sale, _seed_opening,
)


def _blocked(db, sql, identity):
    with pytest.raises(IntegrityError, match="禁止改写"):
        db.execute(text(sql), {"id": identity})
    db.rollback()


def test_posted_order_and_cash_facts_are_sealed(fresh_tables, client, db):
    product, _ = api_create_product(client, H)
    other, _ = api_create_product(client, H)
    customer, _ = api_create_customer(client, H)
    supplier, _ = api_create_supplier(client, H)
    bank = _seed_opening(client)
    purchase, payment, _ = _new_paid_purchase(
        client, product_id=product, supplier_id=supplier, bank_id=bank, quantity=6)
    sale, receipt, _ = _new_paid_sale(
        client, product_id=product, customer_id=customer, bank_id=bank)
    for kind, order_id, party in (("sale", sale, "customer_id"), ("purchase", purchase, "supplier_id")):
        for change in (f"{party}=NULL", "status='pending'", "status='cancelled'", "status=NULL",
                       "total_price_l1=total_price_l1+1", "notes='改写'", "account_id=account_id+1"):
            _blocked(db, f"UPDATE {kind}_orders SET {change} WHERE id=:id", order_id)
        _blocked(db, f"DELETE FROM {kind}_orders WHERE id=:id", order_id)
        _blocked(db, f"DELETE FROM {kind}_items WHERE order_id=:id", order_id)
        _blocked(db, f"UPDATE {kind}_items SET quantity_l1=3 WHERE order_id=:id", order_id)
        _blocked(db, f"INSERT INTO {kind}_items (order_id, product_id, quantity_l1, unit_price_l1,"
                     f" tax_rate_l1, total_price_l1) VALUES (:id, {other}, 1, 1, 0, 1)", order_id)
    _blocked(db, "UPDATE sale_items SET unit_cost_l2=0 WHERE order_id=:id", sale)
    for table, identity in (("receipts", receipt), ("payments", payment)):
        for change in ("amount_l1=5", "settled_entity_id=NULL", "bank_transaction_id=NULL",
                       "source_id=NULL", "description='改写'"):
            _blocked(db, f"UPDATE {table} SET {change} WHERE id=:id", identity)
        _blocked(db, f"DELETE FROM {table} WHERE id=:id", identity)
    _blocked(db, "UPDATE opening_balances SET bank_balance_l1=5 WHERE account_id=:id",
             db.execute(text("SELECT account_id FROM opening_balances")).scalar_one())
    for kind, identity in (("sale", sale), ("purchase", purchase)):
        result = client.post(f"/api/{kind}s/{identity}/cancel?cash_handling=refund", headers=H)
        assert result.status_code == 200, result.text
        _blocked(db, f"UPDATE {kind}_orders SET status='completed' WHERE id=:id", identity)
        _blocked(db, f"DELETE FROM {kind}_items WHERE order_id=:id", identity)
        assert db.execute(text(f"SELECT status FROM {kind}_orders WHERE id=:id"),
                          {"id": identity}).scalar_one() == "cancelled"



def test_invoice_header_and_lines_lock_together(fresh_tables, client, db):
    from tests.integration.test_invoice_update import _posted_purchase_invoice, _headers

    identity, _, _ = _posted_purchase_invoice(client)
    url = f"/api/invoices/{identity}"
    response = client.put(url, json={"counterparty_name": "另一家供应商"}, headers=_headers())
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "INVOICE_LINE_EDIT_LOCKED"
    assert client.get(url, headers=_headers()).json()["can_edit"] is False
    _blocked(db, "UPDATE invoices SET counterparty_name='改写' WHERE id=:id", identity)
    _blocked(db, "UPDATE invoices SET related_order_id=NULL WHERE id=:id", identity)
    _blocked(db, "UPDATE invoice_items SET quantity_l1=99 WHERE invoice_id=:id", identity)
    _blocked(db, "DELETE FROM invoice_items WHERE invoice_id=:id", identity)


def test_expense_cannot_be_overwritten(fresh_tables, client, db):
    from tests.integration.test_payable_source_split_488 import _expense

    identity = _expense(client)
    response = client.put(f"/api/expenses/{identity}", json={"description": "改写"}, headers=H)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "READONLY_DATA"
    _blocked(db, "UPDATE expenses SET description='改写' WHERE id=:id", identity)
    _blocked(db, "DELETE FROM expenses WHERE id=:id", identity)


def test_asset_original_purchase_cannot_be_repriced(fresh_tables, client, db):
    from tests.integration.test_fixed_asset_card_edit import _create

    identity = _create(client)
    for suffix in ("", "/with-invoice"):
        response = client.put(f"/api/fixed-assets/{identity}{suffix}",
                              json={"original_value": "1350.00", "name": "改写"}, headers=H)
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "READONLY_DATA"
    _blocked(db, "UPDATE fixed_assets SET original_value_l1=20 WHERE id=:id", identity)
    _blocked(db, "UPDATE fixed_assets SET start_date_l1=NULL WHERE id=:id", identity)


def test_expense_refund_reverses_only_its_own_payments(fresh_tables, client, db):
    from tests.integration.test_expense_payment_guard_469 import (
        _create_expense, _pay, _payable_credit_minus_debit, _seed_bank, _snapshot,
    )
    from helpers import get_entity_id
    from decimal import Decimal

    bank = _seed_bank(client)
    expense = _create_expense(client)
    payment_ids = []
    for amount in ("45.00", "55.00"):
        response = _pay(client, expense, amount, bank)
        assert response.status_code == 200, response.text
        payment_ids.append(get_entity_id(response.json()))
    url = f"/api/expenses/{expense}/reverse"
    before = _snapshot(db, bank)
    refused = client.post(url + "?cash_handling=reject", headers=H)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "ORDER_HAS_ACTIVE_CASH_RECORDS"
    assert _snapshot(db, bank) == before
    result = client.post(url + "?cash_handling=refund", headers=H)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["reversed_payment_ids"] == payment_ids
    assert "pending_payments" not in result.json()["data"]
    db.expire_all()
    assert _snapshot(db, bank)["bank_balance"] == Decimal("1000.00")
    assert _payable_credit_minus_debit(db) == Decimal("0.00")
    after = _snapshot(db, bank)
    assert client.post(url + "?cash_handling=refund", headers=H).status_code == 422
    assert _snapshot(db, bank) == after


@pytest.mark.parametrize("mode", ["closed_month", "missing_voucher"])
def test_expense_refund_is_atomic(fresh_tables, client, db, monkeypatch, mode):
    from datetime import date
    from commands import cash_commands
    from helpers import get_account_id
    from models import Expense
    from models_finance import AccountPeriod
    from services.accounting_periods import get_ledger
    from tests.integration.test_expense_payment_guard_469 import (
        _create_expense, _pay, _seed_bank, _snapshot,
    )

    bank = _seed_bank(client)
    expense = _create_expense(client)
    for day in ("2026-10-09", "2026-11-01"):
        response = _pay(client, expense, "50.00", bank, payment_date=day)
        assert response.status_code == 200, response.text
    if mode == "closed_month":
        db.add(AccountPeriod(ledger_id=get_ledger(db, get_account_id()).id, state="closed",
                             date_start=date(2026, 11, 1), date_end=date(2026, 11, 30)))
        db.commit()
        expected = "PERIOD_CLOSED"
    else:
        monkeypatch.setattr(cash_commands, "reverse_journal", lambda *args: None)
        expected = "VALIDATION_ERROR"

    before = _snapshot(db, bank)
    result = client.post(f"/api/expenses/{expense}/reverse?cash_handling=refund", headers=H)
    assert result.status_code in (409, 422), result.text
    assert result.json()["error"]["code"] == expected
    assert _snapshot(db, bank) == before
    assert db.get(Expense, expense).is_reversed is False


@pytest.mark.parametrize("closed_month", [6, 7])
def test_unposted_invoice_cannot_move_across_closed_month(fresh_tables, client, db, closed_month):
    from helpers import get_account_id
    from services.accounting_periods import get_ledger, mark_period_closed
    from tests.integration.test_invoice_update import _create_manual_invoice, _headers

    _seed_opening(client)
    invoice_id = _create_manual_invoice(client)
    mark_period_closed(db, get_ledger(db, get_account_id()).id, f"2026-{closed_month:02d}")
    db.commit()
    url = f"/api/invoices/{invoice_id}"
    result = client.put(url, json={"issue_date": "2026-07-01"}, headers=_headers())
    assert result.status_code == 409, result.text
    assert result.json()["error"]["code"] == "PERIOD_CLOSED"
    original = client.get(url, headers=_headers()).json()
    assert original["issue_date"] == "2026-06-15T00:00:00"
    assert original["can_edit"] is (closed_month != 6)


def test_reversal_flag_requires_journal_reversal(fresh_tables, client, db):
    from tests.integration.test_payable_source_split_488 import _expense

    _seed_opening(client)
    expense_id = _expense(client)
    _blocked(db, "UPDATE expenses SET is_reversed=1 WHERE id=:id", expense_id)
    _blocked(db, "UPDATE opening_balances SET is_reversed=1 WHERE id=:id",
             db.execute(text("SELECT id FROM opening_balances")).scalar_one())
    assert db.execute(text("SELECT is_reversed FROM opening_balances")).scalar_one() == 0
    assert db.execute(text("SELECT is_reversed FROM expenses WHERE id=:id"),
                      {"id": expense_id}).scalar_one() == 0


def test_unique_invoice_number_does_not_allow_replace(fresh_tables, client, db):
    """普通 SQLite 连接默认不递归触发 DELETE，换主键重插也不能覆盖已入账票。"""
    import sqlite3
    from contextlib import closing
    from models import Invoice
    from tests.integration.test_invoice_update import _posted_purchase_invoice

    identity, _, _ = _posted_purchase_invoice(client)
    columns = ", ".join(c.name for c in Invoice.__table__.columns if c.name != "id")
    with closing(sqlite3.connect(db.bind.url.database)) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="禁止改写"):
            connection.execute(f"INSERT OR REPLACE INTO invoices ({columns}) "
                               f"SELECT {columns} FROM invoices WHERE id=?", (identity,))
        connection.rollback()
    assert db.get(Invoice, identity) is not None


@pytest.mark.parametrize("kind", ["sales", "purchases"])
def test_no_settlement_against_unconfirmed_draft(fresh_tables, client, db, kind):
    from tests.integration.test_order_draft_boundary import _draft
    from models import Payment, Receipt

    bank = _seed_opening(client)
    draft = _draft(db, kind)
    pid, _ = api_create_product(client, H)
    common = {"product_id": pid, "quantity": 1}
    if kind == "sales":
        customer, _ = api_create_customer(client, H)
        patch = {"customer_id": customer, "items": [dict(common, gross_unit_price="101.00")]}
        cash = {"sale_order_id": draft.id, "receipt_date": "2026-06-06",
                "receipt_method": "company"}
        endpoint, model = "receipts", Receipt
    else:
        supplier, _ = api_create_supplier(client, H)
        patch = {"supplier_id": supplier, "inventory_account_code": "1405",
                 "items": [dict(common, unit_price="50.00", tax_rate="0")]}
        cash = {"payment_method": "company", "withholding_tax_amount": 0,
                "payment_type": "purchase", "related_entity_type": "purchase_order",
                "related_entity_id": draft.id, "payment_date": "2026-06-06"}
        endpoint, model = "payments", Payment
    url = f"/api/{kind}/{draft.id}"
    response = client.put(url, headers=H, json=patch)
    assert response.status_code == 200, response.text
    response = client.post(f"/api/{endpoint}", headers=H,
                           json=dict(cash, bank_account_id=bank, amount="20.00", description="测试草稿"))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ORDER_INVALID_STATE"
    assert db.query(model).count() == 0
    assert client.delete(url, headers=H).status_code == 200


def test_inventory_tracking_cannot_hide_prior_stock(fresh_tables, client, db):
    from models import Inventory, Product

    product, _ = api_create_product(client, H)
    customer, _ = api_create_customer(client, H)
    supplier, _ = api_create_supplier(client, H)
    bank = _seed_opening(client)
    purchase, _, _ = _new_paid_purchase(
        client, product_id=product, supplier_id=supplier, bank_id=bank, quantity=6)
    sale, _, _ = _new_paid_sale(client, product_id=product, customer_id=customer, bank_id=bank)
    response = client.put(f"/api/products/{product}", json={"track_inventory": False}, headers=H)
    assert response.status_code == 409, response.text
    assert db.get(Product, product).track_inventory_l3 is True

    # 存量账本可能在登记后改过商品设置，撤销必须沿原库存流水还原。
    db.load_history((db.get(Product, product), {"track_inventory_l3": False}))
    for kind, identity, qty in (("sales", sale, 6), ("purchases", purchase, 0)):
        response = client.post(f"/api/{kind}/{identity}/cancel?cash_handling=refund", headers=H)
        assert response.status_code == 200, response.text
        db.expire_all()
        row = db.query(Inventory).filter_by(product_id=product).one()
        assert row.quantity_l4 == qty
        assert row.total_value_l4 == 50 * qty


def test_pending_with_invoice_not_a_blank_draft(fresh_tables, db, client):
    from models import Invoice
    from tests.integration.test_invoice_update import _create_manual_invoice
    from tests.integration.test_order_draft_boundary import _draft

    order = _draft(db, "sales")
    identity = _create_manual_invoice(client)
    invoice = db.get(Invoice, identity)
    invoice.related_order_type = "sale_order"
    invoice.related_order_id = order.id
    db.commit()
    assert client.get(f"/api/sales/{order.id}", headers=H).json()["can_edit"] is False
    _blocked(db, "UPDATE sale_orders SET notes='改写' WHERE id=:id", order.id)
    _blocked(db, "DELETE FROM sale_orders WHERE id=:id", order.id)
    assert db.get(Invoice, identity).related_order_id == order.id
