"""#465 无损益月结：执行响应、预览与同月新增销售/采购/费用拦截保持一致。"""
import uuid

import pytest

from factories import api_create_customer, api_create_supplier
from helpers import get_entity_id
from models import Expense, Inventory, PurchaseOrder, SaleOrder
from models_finance import AccountMove, AccountPeriod, Ledger
from tests.integration.test_sale_items_edit import _h, _seed_stock

PERIOD = "2026-06"


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _close(client, month=PERIOD):
    response = client.post("/api/finance/month-close", headers=_h(),
                           json={"period": month, "require_confirm": True})
    assert response.status_code == 200, response.text
    return response.json()


def _preview(client, month=PERIOD):
    response = client.get("/api/finance/month-close/preview", headers=_h(),
                          params={"period": month})
    assert response.status_code == 200, response.text
    return response.json()


def _snapshot(db):
    db.expire_all()
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    return {
        "stock": [(row.product_id, row.quantity_l4, str(row.total_value_l4))
                  for row in db.query(Inventory).order_by(Inventory.product_id)],
        "moves": [(m.id, m.source_type, bool(m.is_reversal), str(m.date_l1))
                  for m in db.query(AccountMove)
                  .filter(AccountMove.ledger_id == ledger.id)
                  .order_by(AccountMove.id)],
        "sales": db.query(SaleOrder).count(),
        "purchases": db.query(PurchaseOrder).count(),
        "expenses": db.query(Expense).count(),
    }


def _sale_payload(product_id, customer_id, day="2026-06-05"):
    return {
        "business_date": day, "payment_status": "unpaid", "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 1, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }


def _purchase_payload(product_id, supplier_id, day="2026-06-01"):
    return {
        "supplier_id": supplier_id, "business_date": day, "payment_method": "company",
        "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "50.00"}],
        "idempotency_key": uuid.uuid4().hex,
        "evidence": "手写收据，供货人签字",
    }


def _expense_payload(day="2026-06-15"):
    return {
        "functional_category": "管理费用", "payment_status": "unpaid",
        "category": "房租", "amount": "100.00", "expense_date": day,
        "payment_method": "company", "description": "虚构无损益月结后新增费用",
    }


class TestPurchaseOnlyMonthClose:
    def test_execution_response_and_preview_agree_without_zero_voucher(self, client, db):
        _seed_stock(client)
        db.expire_all()
        ledger = db.query(Ledger).filter(Ledger.code == "test").one()

        result = _close(client)

        assert result["status"] == "ok"
        assert result["period_close"]["voucher_posted"] is False
        assert result["closed_state"] == _preview(client)["closed_state"]
        assert result["closed_state"]["closed"] is True
        assert result["closed_state"]["label"] == "已月结"
        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == "period_close",
        ).count() == 0, "无损益月份不得制造零金额结转凭证"
        row = db.query(AccountPeriod).filter(
            AccountPeriod.ledger_id == ledger.id, AccountPeriod.name == PERIOD).one()
        assert row.state == "closed" and row.profit_closed is True

    def test_same_month_new_sale_purchase_expense_rejected(self, client, db):
        product_id = _seed_stock(client)
        customer_id, _ = api_create_customer(client, _h())
        supplier_id, _ = api_create_supplier(client, _h())
        _close(client)
        before = _snapshot(db)

        sale = client.post("/api/sales/no-invoice", headers=_h(),
                           json=_sale_payload(product_id, customer_id))
        purchase = client.post("/api/purchases/no-invoice", headers=_h(),
                               json=_purchase_payload(product_id, supplier_id))
        expense = client.post("/api/expenses", headers=_h(), json=_expense_payload())

        for response, action in ((sale, "新增销售"), (purchase, "新增采购"), (expense, "直接补录")):
            assert response.status_code == 409, response.text
            error = _error(response)
            assert error["code"] == "PERIOD_CLOSED", error
            assert error["data"]["period"] == PERIOD, error
            assert error["data"]["action"] == action, error
        db.expire_all()
        assert _snapshot(db) == before

    def test_next_month_business_still_allowed(self, client, db):
        product_id = _seed_stock(client)
        customer_id, _ = api_create_customer(client, _h())
        supplier_id, _ = api_create_supplier(client, _h())
        _close(client)

        sale = client.post("/api/sales/no-invoice", headers=_h(),
                           json=_sale_payload(product_id, customer_id, day="2026-07-05"))
        purchase = client.post("/api/purchases/no-invoice", headers=_h(),
                               json=_purchase_payload(product_id, supplier_id, day="2026-07-01"))
        expense = client.post("/api/expenses", headers=_h(),
                              json=_expense_payload(day="2026-07-15"))

        assert sale.status_code == 200, sale.text
        assert purchase.status_code == 200, purchase.text
        assert expense.status_code == 200, expense.text

    def test_same_key_retry_after_close_returns_first_sale(self, client, db):
        product_id = _seed_stock(client)
        customer_id, _ = api_create_customer(client, _h())
        payload = _sale_payload(product_id, customer_id)
        first = client.post("/api/sales/no-invoice", headers=_h(), json=payload)
        assert first.status_code == 200, first.text
        first_id = get_entity_id(first.json())
        _close(client)

        retried = client.post("/api/sales/no-invoice", headers=_h(), json=payload)

        assert retried.status_code == 200, retried.text
        assert get_entity_id(retried.json()) == first_id
        db.expire_all()
        assert db.query(SaleOrder).count() == 1

    def test_same_key_retry_after_close_returns_first_purchase(self, client, db):
        product_id = _seed_stock(client)
        supplier_id, _ = api_create_supplier(client, _h())
        payload = _purchase_payload(product_id, supplier_id)
        first = client.post("/api/purchases/no-invoice", headers=_h(), json=payload)
        assert first.status_code == 200, first.text
        first_id = get_entity_id(first.json())
        _close(client)

        retried = client.post("/api/purchases/no-invoice", headers=_h(), json=payload)

        assert retried.status_code == 200, retried.text
        assert get_entity_id(retried.json()) == first_id
        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2  # 种子采购 + 首次提交
