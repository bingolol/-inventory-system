"""#396 片③：红字发票缺开票日期必须被拒，不回退到原票日期。

红票记账日取自身开票日期（片①），所以开票日期缺值时整条冲红链不可入账。
列上 `issue_date_l1` 是非空的，缺值在写库阶段会变成完整性异常；这里要求
在命令层先给出业务错误（TRUTH_SOURCE_FIELD_MISSING），不猜、不回退原票日期。
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.orders import CreateInvoice
from errors import BusinessError, ErrorCode
from factories import api_create_product
from helpers import get_account_id
from models import Invoice
from tests.integration.test_purchase_invoice_vat import _headers

RED_ISSUE_DATE = "2026-08-10"


def _blue_invoice(client, db):
    product_id, _ = api_create_product(client, _headers())
    invoice_no = f"S396-BLUE-{uuid.uuid4().hex[:8].upper()}"
    response = client.post("/api/invoices/quick", headers=_headers(), json={
        "invoice_no": invoice_no, "invoice_code": "",
        "direction": "in", "invoice_type": "special",
        "amount_with_tax": "113.00", "tax_rate": "0.13", "tax_amount": "13.00",
        "counterparty_name": "虚构供应商", "seller_name": "虚构供应商",
        "buyer_name": "本公司", "issue_date": "2026-06-15",
        "is_red_invoice": False, "certification_status": "n_a",
        "purchase_order_action": "auto_create", "payment_method": "company",
        "business_date": "2026-06-15",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.13",
                   "tax_amount": "13.00", "amount_with_tax": "113.00"}],
    })
    assert response.status_code == 200, response.text
    db.expire_all()
    return db.query(Invoice).filter(Invoice.invoice_no == invoice_no).one()


def _red_command(db, blue, *, issue_date):
    item = sorted(blue.items, key=lambda row: row.id)[0]
    return CreateInvoice(
        account_id=get_account_id(), operator="user",
        invoice_no=f"S396-RED-{uuid.uuid4().hex[:8].upper()}",
        invoice_code="", direction="in", invoice_type="special",
        tax_rate=None, amount_without_tax=Decimal("-100.00"),
        tax_amount=Decimal("-13.00"), amount_with_tax=Decimal("-113.00"),
        counterparty_name=blue.counterparty_name, seller_name="虚构供应商",
        buyer_name="本公司", issue_date=issue_date,
        certification_status="n_a", is_red_invoice=True,
        related_original_invoice_id=blue.id, change_type="correction",
        items=[{"product_id": item.product_id, "quantity": -1,
                "unit_price": "100.00", "tax_rate": "0.13",
                "original_invoice_item_id": item.id,
                "amount_without_tax": "-100.00", "tax_amount": "-13.00",
                "amount_with_tax": "-113.00"}],
        payment_method="company",
    )


class TestRedInvoiceIssueDateRequired:
    def test_red_without_issue_date_is_rejected(self, client, db):
        """红票缺开票日期 → TRUTH_SOURCE_FIELD_MISSING，且不落库。"""
        blue = _blue_invoice(client, db)
        cmd = _red_command(db, blue, issue_date=None)
        with pytest.raises(BusinessError) as caught:
            dispatch(cmd, db)
        assert caught.value.code is ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert caught.value.data["field"] == "CreateInvoice.issue_date"
        db.expire_all()
        assert db.query(Invoice).filter(Invoice.invoice_no == cmd.invoice_no).first() is None

    def test_red_with_issue_date_is_accepted(self, client, db):
        """同构造补上开票日期 → 正常建票，开票日期按票面值落库。"""
        blue = _blue_invoice(client, db)
        cmd = _red_command(db, blue, issue_date=RED_ISSUE_DATE)
        red = dispatch(cmd, db)
        db.expire_all()
        stored = db.get(Invoice, red.id)
        assert stored.issue_date_l1.date() == date(2026, 8, 10), stored.issue_date_l1
