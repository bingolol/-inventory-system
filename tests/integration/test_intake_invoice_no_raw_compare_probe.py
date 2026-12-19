"""复现：收件原文票号带空格时，入账前的票号查重是否漏检已存在发票。

背景（冲突取舍评估 §5）：`_post_intake` 里「入账前再次核对票号」用
`Invoice.invoice_no == intake.invoice_no` 直接比原文，而正式发票落库时经过
normalize_invoice_no（去空白+大写）。若收件原文是「ABC 123」、正式发票是
「ABC123」，前置查重会漏，走到后面的唯一约束或 _resolve_invoice_no 才兜。

本用例只断言「是否漏检」这一事实，不预设修法。
"""
from datetime import datetime
from decimal import Decimal

import models
from helpers import get_account_id


def _make_intake(db, invoice_no):
    intake = models.InvoiceIntake(
        account_id=get_account_id(),
        file_sha256="0" * 64,
        source="manual",
        invoice_no=invoice_no,
        status="pending",
        created_at=datetime(2026, 3, 1),
    )
    db.add(intake)
    db.flush()
    return intake


def _make_invoice(db, invoice_no):
    row = models.Invoice(
        account_id=get_account_id(), invoice_no=invoice_no, direction="in",
        invoice_type="ordinary",
        amount_without_tax_l1=Decimal("100"), tax_amount_l1=Decimal("7"),
        amount_with_tax_l1=Decimal("107"), tax_rate_l1=None,
        counterparty_name="虚构供应商", issue_date_l1=datetime(2026, 3, 1),
        certification_status_l3="n_a", is_red_invoice=False,
        change_type_l1="normal", review_status_l1="not_required",
    )
    db.add(row)
    db.flush()
    return row


def test_raw_space_in_intake_no_does_not_match_normalized_invoice(client, db):
    """收件原文「ABC 123」 vs 正式发票「ABC123」：原文比对应当漏检。"""
    invoice = _make_invoice(db, "ABC123")
    intake = _make_intake(db, "ABC 123")
    db.commit()

    # 复现被测表达式本身：前置查重用的就是这条 filter。
    hit = db.query(models.Invoice).filter(
        models.Invoice.account_id == get_account_id(),
        models.Invoice.invoice_no == intake.invoice_no,
    ).first()

    # 归一化后本应命中同一张发票——证明「漏检」不是因为两张票真的不同。
    from schemas.invoice import normalize_invoice_no
    assert normalize_invoice_no(intake.invoice_no) == invoice.invoice_no

    # 事实：原文比对查不到（漏检）。
    assert hit is None, (
        "原文比对意外命中了；说明该段已改成归一化比对，本缺陷不存在"
    )
