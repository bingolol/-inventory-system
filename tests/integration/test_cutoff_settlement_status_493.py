"""#493 指定截止日核对：能复核的订单结算状态照常核对，无法还原的列跳过清单说明。

复验报告规格轴 5：
- 付款 100 后把订单状态改为未付，全量核对检出 purchase_order_payment_status 差异；
  指定 2026-06-30 后显示相符、跳过清单只有库存明细剩余价值与银行账户余额，月结成功；
- 口径：按截止日重算能够复核的核销状态；无法还原的明确列出未核项目及原因，
  不能拿今天的状态回填历史，也不能静默跳过。
"""
import uuid

import pytest

from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_supplier,
)
from helpers import get_account_id, make_headers
from models import PurchaseOrder, SaleOrder

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _opening(client):
    resp = client.post("/api/opening-balances", json={
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": "1000.00",
        "accounts_receivable": "0", "inventory_value": "0",
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": "1000.00", "retained_earnings": "0", "force": False,
    }, headers=H)
    assert resp.status_code in (200, 201), resp.text


def _purchase(client, supplier_id, product_id):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
        "idempotency_key": f"cut493-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _pay_purchase(client, purchase_id, bank_id, date_str="2026-06-15"):
    resp = client.post("/api/payments", json={
        "withholding_tax_amount": 0, "payment_type": "purchase",
        "related_entity_type": "purchase_order", "related_entity_id": purchase_id,
        "amount": "100.00", "payment_method": "company",
        "payment_date": date_str, "description": "虚构采购付款",
        "bank_account_id": bank_id,
    }, headers=H)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _seed_stock(client):
    supplier_id, _ = api_create_supplier(client, H)
    product_id, _ = api_create_product(client, H)
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 200, "unit_price": "50.00"}],
        "idempotency_key": f"seed493-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return product_id


def _sale(client, customer_id, product_id):
    resp = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _receipt(client, sale_id, bank_id, date_str="2026-06-20", amount="202.00"):
    resp = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "amount": amount,
        "receipt_date": date_str, "receipt_method": "company",
        "bank_account_id": bank_id, "description": "虚构收款",
    }, headers=H)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _reconcile(client, as_of=None):
    params = {"as_of": as_of} if as_of else {}
    resp = client.get("/api/accounting/independent-reconciliation",
                      params=params, headers=H)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body.get("data", body)


def _status_items(data, category):
    return [row for row in data["items"] if row["category"] == category]


def _set_status(db, model, row_id, value):
    db.expire_all()
    row = db.get(model, row_id)
    row.payment_status = value
    db.commit()


class TestCutoffSettlementStatus:
    def test_指定截止日仍检出采购单付款状态异常且月结被阻断(self, client, db):
        bank_id, _ = api_create_bank_account(client, H)
        _opening(client)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商截止")
        product_id, _ = api_create_product(client, H)
        purchase_id = _purchase(client, supplier_id, product_id)
        _pay_purchase(client, purchase_id, bank_id, "2026-06-15")
        _set_status(db, PurchaseOrder, purchase_id, "unpaid")

        data = _reconcile(client, "2026-06-30")
        status_items = _status_items(data, "purchase_order_payment_status")
        assert len(status_items) == 1, status_items
        assert status_items[0]["status"] == "difference", status_items[0]
        assert status_items[0]["expected_value"] == "已支付"
        assert data["status"] == "differences_found"

        preview = client.get("/api/finance/month-close/preview",
                             params={"period": "2026-06"}, headers=H)
        assert preview.status_code == 200, preview.text
        assert preview.json()["can_close"] is False

    def test_指定截止日仍检出销售单收款状态异常(self, client, db):
        bank_id, _ = api_create_bank_account(client, H)
        _opening(client)
        customer_id, _ = api_create_customer(client, H)
        product_id = _seed_stock(client)
        sale_id = _sale(client, customer_id, product_id)
        _receipt(client, sale_id, bank_id, "2026-06-20")
        _set_status(db, SaleOrder, sale_id, "unpaid")

        data = _reconcile(client, "2026-06-30")
        status_items = _status_items(data, "sale_order_payment_status")
        assert len(status_items) == 1, status_items
        assert status_items[0]["status"] == "difference", status_items[0]
        assert status_items[0]["expected_value"] == "已支付"
        assert data["status"] == "differences_found"

    def test_正常跨期收款不误拦并列入未核清单说明原因(self, client, db):
        bank_id, _ = api_create_bank_account(client, H)
        _opening(client)
        customer_id, _ = api_create_customer(client, H)
        product_id = _seed_stock(client)
        sale_id = _sale(client, customer_id, product_id)
        _receipt(client, sale_id, bank_id, "2026-07-10")

        data = _reconcile(client, "2026-06-30")
        assert _status_items(data, "sale_order_payment_status") == []
        assert data["status"] == "passed", data["status"]
        skip = next(
            row for row in data["coverage"]["skipped"]
            if "收款状态" in row["object"])
        assert "截止日后" in skip["reason"]
        assert skip["categories"] == ["sale_order_payment_status"]
        assert skip["source_ids"] == [sale_id]

        today = _reconcile(client)
        assert _status_items(today, "sale_order_payment_status") == []

    def test_正常跨期付款不误拦并列入未核清单说明原因(self, client, db):
        bank_id, _ = api_create_bank_account(client, H)
        _opening(client)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商跨期")
        product_id, _ = api_create_product(client, H)
        purchase_id = _purchase(client, supplier_id, product_id)
        _pay_purchase(client, purchase_id, bank_id, "2026-07-10")

        data = _reconcile(client, "2026-06-30")
        assert _status_items(data, "purchase_order_payment_status") == []
        assert data["status"] == "passed", data["status"]
        skip = next(
            row for row in data["coverage"]["skipped"]
            if "付款状态" in row["object"])
        assert "截止日后" in skip["reason"]
        assert skip["categories"] == ["purchase_order_payment_status"]
        assert skip["source_ids"] == [purchase_id]

    def test_截止日后退货不得计入截止日应结总额(self, client, db):
        bank_id, _ = api_create_bank_account(client, H)
        _opening(client)
        customer_id, _ = api_create_customer(client, H)
        product_id = _seed_stock(client)
        sale_id = _sale(client, customer_id, product_id)
        _receipt(client, sale_id, bank_id, "2026-06-20", "101.00")
        returned = client.post(f"/api/sales/{sale_id}/return", headers=H, json={
            "return_date": "2026-07-10", "reason": "虚构退货",
            "items": [{"product_id": product_id, "quantity": 1}],
        })
        assert returned.status_code == 200, returned.text

        data = _reconcile(client, "2026-06-30")
        # 截止日 6-30 应结 202、已收 101 → 应为部分收款，与当前状态不一致；
        # 但截止日后有退货，无法还原 → 列跳过清单说明原因，不得静默显示相符
        assert _status_items(data, "sale_order_payment_status") == []
        skip = next(
            row for row in data["coverage"]["skipped"]
            if "收款状态" in row["object"])
        assert "截止日后" in skip["reason"]
        assert skip["categories"] == ["sale_order_payment_status"]
        assert skip["source_ids"] == [sale_id]
        assert data["status"] == "passed", data["status"]
