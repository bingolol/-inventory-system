"""收件票号带空格时，入账前的票号核对必须按归一化值命中既有正式发票。

对照 test_review_01_08.test_late_official_invoice_does_not_silently_link_conflicting_intake
（同号但票面不一致 → 409）：本文件钉的是票面一致的那一半——关联既有发票、
不报重号、不另建发票。
"""
from helpers import add_order_action, get_entity_id, headers, order_lines
from models import Invoice
from tests.factories import create_intake

SPACED_NO = "REVIEW-SPACED 123"    # 收件原文：带空格
OFFICIAL_NO = "REVIEW-SPACED123"   # 别的入口建的正式发票：归一化后的号

_DRAFT = {
    "certification_status": "n_a", "is_red_invoice": False, "invoice_no": SPACED_NO,
    "direction": "in", "invoice_type": "ordinary",
    "counterparty_name": "虚构供应商", "seller_name": "虚构销方", "buyer_name": "虚构买方",
    "issue_date": "2026-09-28", "tax_rate": "0.01",
    "amount_with_tax": "113.00", "tax_amount": "1.00",
}


def test_intake_with_spaced_number_links_matching_official_invoice(client, db):
    intake_id = create_intake(client, "带空格票号原件.pdf")
    assert client.patch(f"/api/intakes/{intake_id}", json=_DRAFT, headers=headers()).status_code == 200

    official = client.post("/api/invoices", json=add_order_action({
        **_DRAFT, "invoice_no": OFFICIAL_NO, "amount_without_tax": "112.00"}), headers=headers())
    assert official.status_code == 200, official.text
    official_id = get_entity_id(official.json())
    db.expire_all()
    invoice_count = db.query(Invoice).count()

    posted = client.post(f"/api/intakes/{intake_id}/post", headers=headers(),
                         json=order_lines(amount_with_tax="113.00", tax_amount="1.00", tax_rate="0.01"))
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["status"] == "linked", body
    assert body["invoice_id"] == official_id, body

    db.expire_all()
    assert db.query(Invoice).count() == invoice_count
    assert db.get(Invoice, official_id).invoice_no == OFFICIAL_NO
