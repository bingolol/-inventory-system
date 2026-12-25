"""#477 退货净额端到端：有效退货冲减应收/应付，待核阻断按原总额付款。

覆盖：
- 采购 100 退 50 付 50 后不再欠款，再登记付款被拒；
- 销售 202 退 101 收 101 后订单状态为 paid，不再显示部分收款；
- 红字发票实物退货（无退货单，只有分摊+红票）同样冲减净额；
- 退货证据无法核对时显示待核，不按原单总额继续付款/催收。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

import models
from factories import (
    api_create_bank_account, api_create_customer, api_create_product,
    api_create_sale, api_create_supplier,
)
from helpers import get_account_id, make_headers, PAID_IN_FULL_HINT

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _fund_bank(client, balance="10000.00"):
    bank_id, _ = api_create_bank_account(client, H)
    resp = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False,
        "date": "2026-01-01", "bank_balance": balance, "paid_in_capital": balance,
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return bank_id


def _buy(client, product_id, supplier_id, quantity, unit_price="50.00", date="2026-08-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": date,
        "payment_method": "company", "payment_status": "unpaid",
        "purpose": "resale", "evidence": "虚构签收单",
        "idempotency_key": uuid.uuid4().hex,
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _sell(client, product_id, customer_id, quantity, price="101.00", date="2026-08-05"):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id, "business_date": date,
        "payment_status": "unpaid", "idempotency_key": uuid.uuid4().hex,
        "items": [{"product_id": product_id, "quantity": quantity, "gross_unit_price": price}],
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _return_sale(client, order_id, product_id, quantity, date="2026-08-09"):
    return client.post(f"/api/sales/{order_id}/return", headers=H, json={
        "return_date": date, "reason": "虚构部分退货",
        "items": [{"product_id": product_id, "quantity": quantity}],
    })


def _return_purchase(client, order_id, product_id, quantity, date="2026-08-09"):
    return client.post(f"/api/purchases/{order_id}/return", headers=H, json={
        "return_date": date, "reason": "虚构部分退货",
        "items": [{"product_id": product_id, "quantity": quantity}],
    })


def _pay_purchase(client, order_id, amount, bank_id, date="2026-08-10"):
    return client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": order_id, "amount": str(amount),
        "payment_method": "company", "payment_date": date,
        "bank_account_id": bank_id, "description": "虚构采购付款",
    }, headers=H)


def _receive_sale(client, order_id, amount, bank_id, date="2026-08-10"):
    return client.post("/api/receipts", json={
        "sale_order_id": order_id, "amount": str(amount),
        "receipt_date": f"{date}T00:00:00", "receipt_method": "company",
        "bank_account_id": bank_id, "description": "虚构销售收款",
    }, headers=H)


def _purchase(client, order_id):
    resp = client.get(f"/api/purchases/{order_id}", headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sale(client, order_id):
    resp = client.get(f"/api/sales/{order_id}", headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_error(resp, code, status=409):
    assert resp.status_code == status, resp.text
    error = resp.json()["error"]
    assert error["code"] == code
    return error


def test_purchase_return_then_pay_net_and_extra_payment_rejected(client, db):
    bank_id = _fund_bank(client)
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    order_id = _buy(client, product_id, supplier_id, 2)  # 100.00

    resp = _return_purchase(client, order_id, product_id, 1)  # 退 50.00
    assert resp.status_code == 200, resp.text
    assert _purchase(client, order_id)["payment_status"] == "unpaid"

    paid = _pay_purchase(client, order_id, "50.00", bank_id)
    assert paid.status_code == 200, paid.text
    assert _purchase(client, order_id)["payment_status"] == "paid"

    db.expire_all()
    payments_before = db.query(models.Payment).filter_by(
        account_id=get_account_id(), settled_entity_type="purchase_order",
        settled_entity_id=order_id).count()
    extra = _pay_purchase(client, order_id, "10.00", bank_id)
    error = _assert_error(extra, "VALIDATION_ERROR", status=422)
    assert PAID_IN_FULL_HINT in error["message"]
    db.expire_all()
    assert db.query(models.Payment).filter_by(
        account_id=get_account_id(), settled_entity_type="purchase_order",
        settled_entity_id=order_id).count() == payments_before


def test_sale_return_then_receipt_marks_order_paid(client, db):
    bank_id = _fund_bank(client)
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    customer_id, _ = api_create_customer(client, H)
    _buy(client, product_id, supplier_id, 10)
    order_id = _sell(client, product_id, customer_id, 2)  # 202.00

    resp = _return_sale(client, order_id, product_id, 1)  # 退 101.00
    assert resp.status_code == 200, resp.text
    assert _sale(client, order_id)["payment_status"] == "unpaid"

    received = _receive_sale(client, order_id, "101.00", bank_id)
    assert received.status_code == 200, received.text
    assert _sale(client, order_id)["payment_status"] == "paid"


def test_sale_red_invoice_physical_return_nets_with_receipt(client, db):
    bank_id = _fund_bank(client)
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    _buy(client, product_id, supplier_id, 10)
    customer_id, _ = api_create_customer(client, H)
    order_id, _ = api_create_sale(
        client, H, product_id, customer_id, qty=2,
        unit_price="101.00", tax_rate=0, business_date="2026-08-05")
    db.expire_all()
    original = db.query(models.Invoice).filter(
        models.Invoice.related_order_type == "sale_order",
        models.Invoice.related_order_id == order_id,
        models.Invoice.is_red_invoice.is_(False),
    ).one()
    item = original.items[0]
    red_resp = client.post("/api/invoices/quick", headers=H, json={
        "certification_status": "n_a",
        "invoice_no": f"RED-477-{uuid.uuid4().hex[:8].upper()}",
        "direction": "out", "invoice_type": original.invoice_type,
        "amount_with_tax": "-101.00", "amount_without_tax": "-101.00",
        "tax_rate": None, "tax_amount": "0.00",
        "counterparty_name": original.counterparty_name,
        "seller_name": original.seller_name or "",
        "buyer_name": original.buyer_name or "",
        "issue_date": "2026-08-09", "is_red_invoice": True,
        "related_original_invoice_id": original.id,
        "change_type": "return", "change_date": "2026-08-09",
        "items": [{
            "product_id": product_id, "quantity": 1,
            "unit_price": str(item.unit_price_l1), "tax_rate": str(item.tax_rate_l1),
            "amount_without_tax": "-101.00", "tax_amount": "0.00",
            "amount_with_tax": "-101.00", "original_invoice_item_id": item.id,
        }],
    })
    assert red_resp.status_code == 200, red_resp.text
    red_id = red_resp.json()["data"]["id"]
    reverse = client.post(f"/api/invoices/{original.id}/reverse", headers=H,
                          json={"red_invoice_id": red_id, "reason": "实物退货"})
    assert reverse.status_code == 200, reverse.text

    received = _receive_sale(client, order_id, "101.00", bank_id)
    assert received.status_code == 200, received.text
    assert _sale(client, order_id)["payment_status"] == "paid"


def test_purchase_needs_review_blocks_payment_by_original_total(client, db):
    bank_id = _fund_bank(client)
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    order_id = _buy(client, product_id, supplier_id, 2)  # 100.00
    db.add(models.ReturnAllocation(
        account_id=get_account_id(), order_type="purchase_order", order_id=order_id,
        product_id=product_id, return_type="purchase_return", return_id=999999,
        return_date=date(2026, 8, 9),
        quantity=Decimal("1"), original_quantity=Decimal("2"),
        cumulative_quantity=Decimal("1"), original_cost=Decimal("50"),
        prior_cost=Decimal("0"), current_cost=Decimal("50"),
        original_tax=Decimal("0"), prior_tax=Decimal("0"), current_tax=Decimal("0"),
        basis_json={"source": "legacy_unknown"},
    ))
    db.commit()

    db.expire_all()
    payments_before = db.query(models.Payment).count()
    resp = _pay_purchase(client, order_id, "50.00", bank_id)
    error = _assert_error(resp, "ORDER_SETTLEMENT_NEEDS_REVIEW")
    assert "待核" in error["message"]
    assert "不能按原单总额 100.00 元继续付款" in error["message"]
    db.expire_all()
    assert db.query(models.Payment).count() == payments_before


def test_sale_needs_review_not_in_pending_collection_list(client, db):
    bank_id = _fund_bank(client)
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    customer_id, _ = api_create_customer(client, H)
    _buy(client, product_id, supplier_id, 10)
    order_id = _sell(client, product_id, customer_id, 2)  # 202.00
    db.add(models.ReturnAllocation(
        account_id=get_account_id(), order_type="sale_order", order_id=order_id,
        product_id=product_id, return_type="sale_return", return_id=888888,
        return_date=date(2026, 8, 9),
        quantity=Decimal("1"), original_quantity=Decimal("2"),
        cumulative_quantity=Decimal("1"), original_cost=Decimal("50"),
        prior_cost=Decimal("0"), current_cost=Decimal("50"),
        original_tax=Decimal("0"), prior_tax=Decimal("0"), current_tax=Decimal("0"),
        basis_json={"source": "legacy_unknown"},
    ))
    db.commit()

    # 收款登记触发状态重算：保持待核，不按原单总额继续催收
    received = _receive_sale(client, order_id, "50.00", bank_id)
    assert received.status_code == 200, received.text
    assert _sale(client, order_id)["payment_status"] == "needs_review"

    resp = client.get("/api/sales", params={"page": 1, "page_size": 100,
                                            "payment_status": "unpaid"}, headers=H)
    assert resp.status_code == 200, resp.text
    assert order_id not in {row["id"] for row in resp.json()["items"]}
    resp = client.get("/api/sales", params={"page": 1, "page_size": 100,
                                            "payment_status": "needs_review"}, headers=H)
    assert resp.status_code == 200, resp.text
    assert order_id in {row["id"] for row in resp.json()["items"]}
