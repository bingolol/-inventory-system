"""发票代码+号码同账本唯一（#唯一性约束）。"""

import uuid

from factories import ensure_test_product
from helpers import get_account_id, make_headers


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _uniq(prefix="UQ-INV"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}".upper()


def _payload(product_id, invoice_no, invoice_code=""):
    return {
        "invoice_no": invoice_no,
        "invoice_code": invoice_code,
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "113.00",
        "tax_rate": "0.13",
        "tax_amount": "13.00",
        "counterparty_name": "发票唯一性供应商",
        "seller_name": "发票唯一性供应商",
        "buyer_name": "本公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [
            {"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}
        ],
    }


class TestInvoiceCodeNoUnique:
    def test_same_no_without_code_is_rejected(self, client):
        product_id = ensure_test_product(get_account_id())
        invoice_no = _uniq()
        first = client.post("/api/invoices/quick",
                            json=_payload(product_id, invoice_no), headers=_headers())
        assert first.status_code == 200, first.text

        duplicate = client.post("/api/invoices/quick",
                                json=_payload(product_id, f" {invoice_no.lower()} "),
                                headers=_headers())
        assert duplicate.status_code == 409, duplicate.text
        error = duplicate.json()["error"]
        assert error["code"] == "INVOICE_DUPLICATE_NUMBER"
        assert "已有记录 ID=" in error["message"]
        assert invoice_no in error["message"]
        assert "发票唯一性供应商" in error["message"]
        assert error["data"]["existing_id"] == first.json()["data"]["id"]
        assert error["data"]["existing_invoice_no"] == invoice_no

    def test_code_makes_number_unique_then_duplicate_code_rejected(self, client):
        product_id = ensure_test_product(get_account_id())
        invoice_no = _uniq()
        first = client.post("/api/invoices/quick",
                            json=_payload(product_id, invoice_no, "code-http-1"),
                            headers=_headers())
        assert first.status_code == 200, first.text
        assert first.json()["data"]["invoice_code"] == "CODE-HTTP-1"

        duplicate = client.post("/api/invoices/quick",
                                json=_payload(product_id, invoice_no, " CODE-HTTP-1 "),
                                headers=_headers())
        assert duplicate.status_code == 409, duplicate.text
        error = duplicate.json()["error"]
        assert error["code"] == "INVOICE_DUPLICATE_NUMBER"
        assert "已有记录 ID=" in error["message"]
        assert "代码=CODE-HTTP-1" in error["message"]
        assert error["data"]["existing_invoice_code"] == "CODE-HTTP-1"
        assert error["data"]["existing_invoice_no"] == invoice_no

        another_code = client.post("/api/invoices/quick",
                                   json=_payload(product_id, invoice_no, "CODE-HTTP-2"),
                                   headers=_headers())
        assert another_code.status_code == 200, another_code.text
