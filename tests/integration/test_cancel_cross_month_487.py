"""#487 跨月退款取消：任一实际写入月份已月结即整单拒绝。

取消和红票不得推断已经发生资金退款。独立冲销须核对真实收付款原日期；
任何实际写入月份已月结均须拒绝，库存、资金、凭证、期间均不变。
"""
import uuid
from decimal import Decimal

import pytest

import models
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_sale,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models import (
    BankAccount,
    Inventory,
    Payment,
    PurchaseOrder,
    Receipt,
    SaleOrder,
)
from models_finance import AccountMove, AccountPeriod, Ledger
from tests.integration.test_cancel_cash_refund_476 import (
    _new_paid_purchase,
    _new_paid_sale,
    _seed_opening,
)
from tests.integration.test_period_lock_464 import _close, _preview

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _snapshot(db):
    """拒绝前后必须完全一致：库存、资金、收付款、凭证与期间状态。"""
    db.expire_all()
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    return {
        "stock": [(row.product_id, row.quantity_l4, str(row.total_value_l4))
                  for row in db.query(Inventory).order_by(Inventory.product_id)],
        "banks": [(row.id, str(row.balance_l4))
                  for row in db.query(BankAccount).order_by(BankAccount.id)],
        "moves": [(m.id, m.source_type, m.source_id, bool(m.is_reversal), str(m.date_l1))
                  for m in db.query(AccountMove)
                  .filter(AccountMove.ledger_id == ledger.id)
                  .order_by(AccountMove.id)],
        "receipts": [(r.id, str(r.amount_l1), str(r.receipt_date_l1), r.description)
                     for r in db.query(Receipt).order_by(Receipt.id)],
        "payments": [(p.id, str(p.amount_l1), str(p.payment_date_l1), p.description)
                     for p in db.query(Payment).order_by(Payment.id)],
        "bank_txs": db.query(models.BankTransaction).count(),
        "periods": [(p.name, p.state, bool(p.cost_closed), bool(p.profit_closed))
                    for p in db.query(AccountPeriod).order_by(AccountPeriod.id)],
    }


def _reopen(client, period):
    resp = client.post("/api/finance/month-close/reopen", headers=H, json={
        "period": period, "reason": "复验跨月退款取消",
    })
    assert resp.status_code == 200, resp.text
    return resp


def _seed_sale_with_july_receipt(client):
    """6 月销售 2 件共 202 元，7 月全额收款。"""
    product_id, _ = api_create_product(client, H)
    bank_id = _seed_opening(client, items=[
        {"product_id": product_id, "quantity": 100, "unit_cost": "50.00"},
    ])
    customer_id, _ = api_create_customer(client, H)
    sale_id, receipt_id, _ = _new_paid_sale(
        client, product_id=product_id, customer_id=customer_id, bank_id=bank_id,
        receipt_date="2026-07-06T00:00:00")
    return sale_id, receipt_id


def _seed_purchase_with_july_payment(client):
    """6 月采购 2 件共 100 元，7 月全额付款。"""
    bank_id = _seed_opening(client)
    supplier_id, _ = api_create_supplier(client, H)
    product_id, _ = api_create_product(client, H)
    purchase_id, payment_id, _ = _new_paid_purchase(
        client, product_id=product_id, supplier_id=supplier_id, bank_id=bank_id,
        payment_date="2026-07-06T00:00:00")
    return purchase_id, payment_id


class TestCrossMonthRefundCancelRejected:
    def test_销售_两月均月结_只重开6月_网页改状态与专用入口均拒绝(self, client, db):
        sale_id, receipt_id = _seed_sale_with_july_receipt(client)
        _close(client, "2026-06")
        # Legitimate setup: reopen the latest closed month before closing July.
        # The refund guard must still cover July even though June is open.
        _reopen(client, "2026-06")
        _close(client, "2026-07")
        assert _preview(client, "2026-06")["closed"] is False
        assert _preview(client, "2026-07")["closed"] is True
        before = _snapshot(db)

        put = client.put(f"/api/sales/{sale_id}", headers=H,
                         json={"status": "cancelled", "cash_handling": "refund"})
        assert put.status_code == 409, put.text
        error = _error(put)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == "2026-07", error
        assert "2026-07" in error["message"], error["message"]
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, sale_id).status == "completed"
        assert _preview(client, "2026-07")["closed"] is True

        direct = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=refund", headers=H)
        assert direct.status_code == 409, direct.text
        assert _error(direct)["code"] == "PERIOD_CLOSED"
        assert _error(direct)["data"]["period"] == "2026-07"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, sale_id).status == "completed"

    def test_采购_两月均月结_只重开6月_网页改状态与专用入口均拒绝(self, client, db):
        purchase_id, payment_id = _seed_purchase_with_july_payment(client)
        _close(client, "2026-06")
        # Legitimate setup: reopen the latest closed month before closing July.
        # The refund guard must still cover July even though June is open.
        _reopen(client, "2026-06")
        _close(client, "2026-07")
        assert _preview(client, "2026-06")["closed"] is False
        assert _preview(client, "2026-07")["closed"] is True
        before = _snapshot(db)

        put = client.put(f"/api/purchases/{purchase_id}", headers=H,
                         json={"status": "cancelled", "cash_handling": "refund"})
        assert put.status_code == 409, put.text
        error = _error(put)
        assert error["code"] == "PERIOD_CLOSED", error
        assert error["data"]["period"] == "2026-07", error
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(PurchaseOrder, purchase_id).status == "completed"

        direct = client.post(f"/api/purchases/{purchase_id}/cancel?cash_handling=refund",
                             headers=H)
        assert direct.status_code == 409, direct.text
        assert _error(direct)["code"] == "PERIOD_CLOSED"
        assert _error(direct)["data"]["period"] == "2026-07"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(PurchaseOrder, purchase_id).status == "completed"

    def test_只结7月_6月未结_退款取消仍被拒(self, client, db):
        sale_id, receipt_id = _seed_sale_with_july_receipt(client)
        _close(client, "2026-07")
        assert _preview(client, "2026-06")["closed"] is False
        before = _snapshot(db)

        resp = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=refund", headers=H)
        assert resp.status_code == 409, resp.text
        assert _error(resp)["code"] == "PERIOD_CLOSED"
        assert _error(resp)["data"]["period"] == "2026-07"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, sale_id).status == "completed"

    def test_同月收付且该月已结_退款取消被拒(self, client, db):
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_id, "quantity": 100, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)
        sale_id, receipt_id, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id,
            receipt_date="2026-06-08T00:00:00")
        _close(client, "2026-06")
        before = _snapshot(db)

        resp = client.put(f"/api/sales/{sale_id}", headers=H,
                          json={"status": "cancelled", "cash_handling": "refund"})
        assert resp.status_code == 409, resp.text
        assert _error(resp)["code"] == "PERIOD_CLOSED"
        assert _error(resp)["data"]["period"] == "2026-06"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, sale_id).status == "completed"

    def test_多笔收款跨多月_任一月份已结即整单拒绝不冲销任何一笔(self, client, db):
        product_id, _ = api_create_product(client, H)
        bank_id = _seed_opening(client, items=[
            {"product_id": product_id, "quantity": 100, "unit_cost": "50.00"},
        ])
        customer_id, _ = api_create_customer(client, H)
        sale_id, receipt_a, _ = _new_paid_sale(
            client, product_id=product_id, customer_id=customer_id, bank_id=bank_id,
            receipt_date="2026-06-08T00:00:00")
        second = client.post("/api/receipts", json={
            "sale_order_id": sale_id, "amount": "50.00",
            "receipt_date": "2026-08-06T00:00:00",
            "receipt_method": "company", "bank_account_id": bank_id,
            "description": "虚构第二笔收款",
        }, headers=H)
        assert second.status_code in (200, 201), second.text
        receipt_b = field(second.json(), "entity_id")
        _close(client, "2026-08")
        before = _snapshot(db)

        resp = client.post(f"/api/sales/{sale_id}/cancel?cash_handling=refund", headers=H)
        assert resp.status_code == 409, resp.text
        assert _error(resp)["code"] == "PERIOD_CLOSED"
        assert _error(resp)["data"]["period"] == "2026-08"
        db.expire_all()
        assert _snapshot(db) == before
        assert db.get(SaleOrder, sale_id).status == "completed"
        # 6 月未结的那笔收款也不能被先冲掉：整单拒绝，不留半笔
        negatives = [r for r in before["receipts"] if Decimal(r[1]) < 0]
        assert negatives == []
        assert db.query(Receipt).filter(Receipt.id.in_([receipt_a, receipt_b])).count() == 2


class TestOpenMonthRefundCancelStillWorks:
    def test_全部写入月份未结_退款取消成功且原样重试不产生新分录(self, client, db):
        sale_id, receipt_id = _seed_sale_with_july_receipt(client)
        first = client.put(f"/api/sales/{sale_id}", headers=H,
                           json={"status": "cancelled", "cash_handling": "refund"})
        assert first.status_code == 200, first.text
        db.expire_all()
        assert db.get(SaleOrder, sale_id).status == "cancelled"
        after_first = _snapshot(db)
        assert any(
            Decimal(row[1]) < 0 and row[3] == f"冲销收款 #{receipt_id}"
            for row in after_first["receipts"]
        )

        retry = client.put(f"/api/sales/{sale_id}", headers=H,
                           json={"status": "cancelled", "cash_handling": "refund"})
        assert retry.status_code == 200, retry.text
        db.expire_all()
        assert _snapshot(db) == after_first

    def test_采购_全部写入月份未结_退款取消成功且原样重试不产生新分录(self, client, db):
        purchase_id, payment_id = _seed_purchase_with_july_payment(client)
        first = client.post(f"/api/purchases/{purchase_id}/cancel?cash_handling=refund",
                            headers=H)
        assert first.status_code == 200, first.text
        db.expire_all()
        assert db.get(PurchaseOrder, purchase_id).status == "cancelled"
        after_first = _snapshot(db)
        assert any(
            Decimal(row[1]) < 0 and row[3] == f"冲销付款 #{payment_id}"
            for row in after_first["payments"]
        )

        retry = client.post(f"/api/purchases/{purchase_id}/cancel?cash_handling=refund",
                            headers=H)
        assert retry.status_code == 409, retry.text
        assert "ORDER_INVALID_STATE" in retry.text
        db.expire_all()
        assert _snapshot(db) == after_first


class TestRedInvoiceCascadeCrossMonth:
    """同类排查：红票整单级联逐笔冲红收款同样按原收款日期写入，不得改写已月结的收款月份。"""

    def test_红票不推断退款且独立冲收款不改写已结月份(self, client, db):
        product_id, _ = api_create_product(client, H, track_inventory=False)
        customer_id, _ = api_create_customer(client, H)
        name = client.get(f"/api/customers/{customer_id}", headers=H).json()["name"]
        bank_id, _ = api_create_bank_account(client, H)
        opening = client.post("/api/opening-balances", json={
            "date": "2026-01-01",
            "cash_balance": "0", "bank_balance": "1000.00",
            "accounts_receivable": "0", "inventory_value": "0",
            "fixed_assets_original": "0", "accumulated_depreciation": "0",
            "intangible_assets_original": "0", "accumulated_amortization": "0",
            "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
            "paid_in_capital": "1000.00", "retained_earnings": "0", "force": False,
        }, headers=H)
        assert opening.status_code == 200, opening.text
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=1, unit_price="100.00",
            tax_rate=0, business_date="2026-06-10",
            counterparty_name=name, buyer_name=name,
        )
        invoice = db.query(models.Invoice).filter(
            models.Invoice.related_order_type == "sale_order",
            models.Invoice.related_order_id == order_id,
            models.Invoice.direction == "out",
        ).first()
        assert invoice is not None
        receipt = client.post("/api/receipts", json={
            "receipt_type": "sale", "related_entity_type": "invoice",
            "related_entity_id": invoice.id, "amount": "100.00",
            "receipt_date": "2026-07-20T00:00:00", "receipt_method": "company",
            "bank_account_id": bank_id, "description": "挂票收款",
        }, headers=H)
        assert receipt.status_code in (200, 201), receipt.text
        _close(client, "2026-07")

        db.expire_all()
        original = db.get(models.Invoice, invoice.id)
        red = client.post("/api/invoices", json={
            "invoice_no": f"INV-RED-{uuid.uuid4().hex[:8]}",
            "direction": "out", "invoice_type": "ordinary",
            "amount_with_tax": "-100.00", "tax_amount": "0.00",
            "amount_without_tax": "-100.00", "tax_rate": None,
            "counterparty_name": original.counterparty_name,
            "issue_date": "2026-08-05T00:00:00",
            "certification_status": "n_a",
            "is_red_invoice": True,
            "related_original_invoice_id": invoice.id, "change_type": "correction",
            "notes": "开票错误红冲", "items": [],
        }, headers=H)
        assert red.status_code == 200, red.text
        red_id = red.json()["entity_id"]
        db.expire_all()
        assert db.get(models.Invoice, red_id).review_status_l1 == "confirmed"
        before = _snapshot(db)

        # A later no-line red invoice cannot authorize a whole-order mirror
        # or an inferred cash refund. Reject it without touching the receipt.
        resp = client.post(f"/api/invoices/{invoice.id}/reverse",
                           json={"red_invoice_id": red_id, "reason": "开票错误"}, headers=H)
        assert resp.status_code == 422, resp.text
        assert _error(resp)["code"] == "VALIDATION_ERROR"
        assert "缺少原发票行" in _error(resp)["data"]["details"]
        db.expire_all()
        assert _snapshot(db) == before

        # The separate actual receipt reversal must enforce its original
        # closed month rather than silently changing the closed cash record.
        receipt_id = field(receipt.json(), "entity_id")
        reverse = client.post(f"/api/receipts/{receipt_id}/reverse", headers=H)
        assert reverse.status_code == 409, reverse.text
        assert _error(reverse)["code"] == "PERIOD_CLOSED"
        db.expire_all()
        assert _snapshot(db) == before
