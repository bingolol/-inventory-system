"""GT-D03：页面采购专票认证返回 422 的回归。

页面走两步：上传专票 → 点「认证」补录认证日期。
修复前上传把进项专票写成 n_a（显示「无需认证」同时又有「认证」按钮），
且前端认证请求不传 certification_date，后端直接 422。
"""
import uuid

from helpers import make_headers
from models import Invoice
from tests.integration.test_purchase_invoice_vat import _switch_to_general


def _headers():
    return make_headers(operator="user")


def _upload(client, *, direction="in", invoice_type="special",
            invoice_no=None, amount_with_tax="1130.00", tax_amount="130.00"):
    invoice_no = invoice_no or f"GTD03-{uuid.uuid4().hex[:10]}"
    response = client.post(
        "/api/invoices/upload",
        files={"file": (f"{invoice_no}.pdf", b"%PDF-fictional-gt-d03", "application/pdf")},
        data={
            "invoice_no": invoice_no,
            "direction": direction,
            "invoice_type": invoice_type,
            "amount_with_tax": amount_with_tax,
            "tax_amount": tax_amount,
            "tax_rate": "0.13",
            "counterparty_name": "虚构供应商",
            "issue_date": "2026-06-15",
        },
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    return response.json(), invoice_no


def test_uploaded_input_special_invoice_is_pending_not_n_a(client, db):
    _switch_to_general(client)
    data, _ = _upload(client)

    assert data["certification_status"] == "pending"


def test_uploaded_input_ordinary_invoice_stays_n_a(client, db):
    _switch_to_general(client)
    data, _ = _upload(client, invoice_type="ordinary", tax_amount="0.00",
                      amount_with_tax="1000.00")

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
