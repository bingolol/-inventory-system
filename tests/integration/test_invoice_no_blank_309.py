"""发票号码录入统一校验（#309）：空串与纯空格一律拒绝，首尾空白先去掉再落库。

覆盖 quick 进/销两个方向、普通录入与更正入口；拒绝时必须是 422，
且不留下发票、销售单、采购单、库存流水任何残留。
"""
import uuid

import pytest

import models
from database import SessionLocal
from factories import ensure_test_product
from helpers import get_account_id, make_headers


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _uniq(prefix="BLANK"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}".upper()


def _quick_out_payload(product_id, invoice_no):
    return {
        "invoice_no": invoice_no,
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "103.00",
        "tax_rate": "0.03",
        "tax_amount": "3.00",
        "counterparty_name": "测试买方公司",
        "seller_name": "本公司",
        "buyer_name": "测试买方公司",
        "issue_date": "2026-06-15",
        "is_red_invoice": False,
        "sale_order_action": "auto_create",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.03"}
        ],
    }


def _quick_in_payload(product_id, invoice_no):
    return {
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "113.00",
        "tax_rate": "0.13",
        "tax_amount": "13.00",
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}
        ],
    }


def _manual_payload(invoice_no):
    return {
        "invoice_no": invoice_no,
        "direction": "in",
        "invoice_type": "ordinary",
        "certification_status": "n_a",
        "is_red_invoice": False,
        "amount_without_tax": "100.00",
        "tax_amount": "13.00",
        "amount_with_tax": "113.00",
        "counterparty_name": "虚构供应商",
        "issue_date": "2026-06-15T00:00:00",
    }


def _residual_counts():
    db = SessionLocal()
    try:
        return {
            "invoice": db.query(models.Invoice).count(),
            "sale_order": db.query(models.SaleOrder).count(),
            "purchase_order": db.query(models.PurchaseOrder).count(),
            "stock_move": db.query(models.StockMove).count(),
        }
    finally:
        db.close()


def _assert_blank_rejected(response):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR", error
    assert "发票号码不能为空" in error["message"], error
    assert error["data"]["details"] == "发票号码不能为空"


@pytest.mark.integration
class TestQuickInvoiceNoBlank:
    """POST /api/invoices/quick 的空号码拦截与首尾空白归一"""

    def test_quick_out_rejects_blank_invoice_no(self, client):
        product_id = ensure_test_product()
        before = _residual_counts()
        for blank in ("", "   "):
            response = client.post("/api/invoices/quick",
                                   json=_quick_out_payload(product_id, blank),
                                   headers=_headers())
            _assert_blank_rejected(response)
        assert _residual_counts() == before

    def test_quick_in_rejects_blank_invoice_no(self, client):
        product_id = ensure_test_product()
        before = _residual_counts()
        for blank in ("", "\t\n "):
            response = client.post("/api/invoices/quick",
                                   json=_quick_in_payload(product_id, blank),
                                   headers=_headers())
            _assert_blank_rejected(response)
        assert _residual_counts() == before

    def test_quick_accepts_real_invoice_no(self, client):
        product_id = ensure_test_product()
        invoice_no = _uniq("QK-REAL")
        response = client.post("/api/invoices/quick",
                               json=_quick_in_payload(product_id, invoice_no),
                               headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no

    def test_quick_trims_surrounding_spaces(self, client):
        product_id = ensure_test_product()
        invoice_no = _uniq("QK-TRIM")
        response = client.post("/api/invoices/quick",
                               json=_quick_in_payload(product_id, f"  {invoice_no} \t"),
                               headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no

        db = SessionLocal()
        try:
            stored = db.query(models.Invoice).filter(
                models.Invoice.invoice_no == invoice_no).first()
            assert stored is not None
            untrimmed = [row.invoice_no for row in db.query(models.Invoice).all()
                         if row.invoice_no != row.invoice_no.strip()]
            assert untrimmed == []
        finally:
            db.close()


@pytest.mark.integration
class TestManualInvoiceNoBlank:
    """POST /api/invoices 与 PUT /api/invoices/{id} 的空号码拦截"""

    def test_manual_create_rejects_blank_invoice_no(self, client):
        before = _residual_counts()
        for blank in ("", "  "):
            response = client.post("/api/invoices", json=_manual_payload(blank),
                                   headers=_headers())
            _assert_blank_rejected(response)
        assert _residual_counts() == before

    def test_manual_update_rejects_blank_invoice_no(self, client):
        invoice_no = _uniq("UPD-BASE")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        for blank in ("", "   "):
            response = client.put(f"/api/invoices/{invoice_id}",
                                  json={"invoice_no": blank}, headers=_headers())
            _assert_blank_rejected(response)

        db = SessionLocal()
        try:
            stored = db.query(models.Invoice).filter(models.Invoice.id == invoice_id).first()
            assert stored.invoice_no == invoice_no
        finally:
            db.close()

    def test_manual_update_trims_surrounding_spaces(self, client):
        invoice_no = _uniq("UPD-BASE")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        renamed = _uniq("UPD-TRIM")
        response = client.put(f"/api/invoices/{invoice_id}",
                              json={"invoice_no": f" {renamed}  "}, headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == renamed

    def test_update_without_invoice_no_keeps_original(self, client):
        invoice_no = _uniq("UPD-KEEP")
        created = client.post("/api/invoices", json=_manual_payload(invoice_no),
                              headers=_headers())
        assert created.status_code == 200, created.text
        invoice_id = created.json()["data"]["id"]

        response = client.put(f"/api/invoices/{invoice_id}",
                              json={"notes": "只改备注"}, headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"]["invoice_no"] == invoice_no
