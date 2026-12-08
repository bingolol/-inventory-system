"""GT-D03：页面采购专票认证返回 422 的回归。

页面走三步：上传专票拿原件路径 → 用原件路径建票 → 点「认证」补录认证日期。
#396 片②之后上传不再直接建票（没有明细行就驱动不了建单），建票统一走 /api/invoices。
修复前上传把进项专票写成 n_a（显示「无需认证」同时又有「认证」按钮），
且前端认证请求不传 certification_date，后端直接 422。
"""
import uuid
from decimal import Decimal

from factories import ensure_test_product
from helpers import make_headers
from models import Invoice
from tests.integration.test_purchase_invoice_vat import _switch_to_general


def _headers():
    return make_headers(operator="user")


def _upload(client, *, direction="in", invoice_type="special",
            invoice_no=None, amount_with_tax="1130.00", tax_amount="130.00",
            tax_rate="0.13"):
    invoice_no = invoice_no or f"GTD03-{uuid.uuid4().hex[:10]}"
    uploaded = client.post(
        "/api/invoices/upload",
        files={"file": (f"{invoice_no}.pdf", b"%PDF-fictional-gt-d03", "application/pdf")},
        headers=_headers(),
    )
    assert uploaded.status_code == 200, uploaded.text
    pdf_path = uploaded.json()["pdf_path"]

    gross = Decimal(amount_with_tax)
    tax = Decimal(tax_amount)
    net = gross - tax
    product_id = ensure_test_product()
    action = "sale_order_action" if direction == "out" else "purchase_order_action"
    response = client.post("/api/invoices/quick", json={
        "invoice_no": invoice_no,
        "direction": direction,
        "invoice_type": invoice_type,
        "amount_with_tax": str(gross),
        "tax_amount": str(tax),
        "tax_rate": tax_rate,
        "counterparty_name": "虚构供应商",
        "seller_name": "虚构供应商",
        "buyer_name": "本账本",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "is_red_invoice": False,
        "pdf_path": pdf_path,
        "payment_method": "company",
        "items": [{
            "product_id": product_id, "quantity": 1,
            "unit_price": str(net), "tax_rate": tax_rate,
            "tax_amount": str(tax), "amount_with_tax": str(gross),
        }],
        action: "auto_create",
    }, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()["data"], invoice_no


def test_uploaded_input_special_invoice_is_pending_not_n_a(client, db):
    _switch_to_general(client)
    data, _ = _upload(client)

    assert data["certification_status"] == "pending"


def test_uploaded_input_ordinary_invoice_stays_n_a(client, db):
    _switch_to_general(client)
    data, _ = _upload(client, invoice_type="ordinary", tax_amount="0.00",
                      amount_with_tax="1000.00", tax_rate="0")

    assert data["certification_status"] == "n_a"


def test_certify_without_date_is_rejected(client, db):
    _switch_to_general(client)
    data, _ = _upload(client)

    response = client.post(f"/api/invoices/{data['id']}/certify",
                           json={}, headers=_headers())

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_certify_with_user_date_marks_invoice_certified(client, db):
    _switch_to_general(client)
    data, _ = _upload(client)

    response = client.post(f"/api/invoices/{data['id']}/certify",
                           json={"certification_date": "2026-06-20"},
                           headers=_headers())

    assert response.status_code == 200, response.text
    db.expire_all()
    invoice = db.get(Invoice, data["id"])
    assert invoice.certification_status_l3 == "certified"
    assert str(invoice.certification_date_l3)[:10] == "2026-06-20"
