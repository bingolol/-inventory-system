"""T5.3 module-1b 两笔示例取数回归（accounting_guide.build_guide_examples）。

口径钉死：赊销样例只取当期 completed+unpaid 销售单，revenue=不含税、
receivable=价税合计（与赊销凭证 借 1122 价税合计 / 贷 6001 不含税 一致）；
收款样例只取当期核销销售单（settled_entity_type=sale_order）的 company 收款。
取不到必须返回 None——空样例前端显示提示，不折算成 0、不造示例数据。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from accounting_guide.basics import build_guide_examples

Q_START = datetime(2026, 7, 1)
Q_END = datetime(2026, 10, 1)  # quarter_bounds 左闭右开


@pytest.fixture
def book(db):
    db.add(models.Account(id=1, name="测试账本", type="company", code="t1b",
                          taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
    db.flush()
    return db


def _sale(book, *, order_no="XS1B", total="1130.00", tax="130.00",
          payment_status="unpaid", status="completed", date=datetime(2026, 8, 5),
          customer_id=None, sale_id=11):
    order = models.SaleOrder(
        id=sale_id, account_id=1, order_no=order_no, order_type="retail",
        total_price_l1=Decimal(total), tax_amount_l1=Decimal(tax),
        payment_status=payment_status, status=status, sale_date_l1=date,
        customer_id=customer_id,
    )
    book.add(order)
    book.flush()
    return order


def _customer(book, name="朝阳贸易", customer_id=5):
    book.add(models.Customer(id=customer_id, account_id=1, name=name))
    book.flush()
    return customer_id


def _receipt(book, *, amount="1130.00", date=datetime(2026, 9, 1),
             settled_type="sale_order", settled_id=11, method="company",
             receipt_type="sale", receipt_id=21):
    receipt = models.Receipt(
        id=receipt_id, account_id=1, receipt_type=receipt_type,
        settled_entity_type=settled_type, settled_entity_id=settled_id,
        amount_l1=Decimal(amount), receipt_method=method,
        receipt_date_l1=date,
    )
    book.add(receipt)
    book.flush()
    return receipt


def test_empty_period_returns_none(book):
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data == {"example_sale": None, "example_receipt": None}


def test_unpaid_sale_becomes_example(book):
    _customer(book)
    _sale(book, customer_id=5)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    sale = data["example_sale"]
    assert sale is not None
    assert sale["date"] == "2026-08-05"
    assert sale["partner"] == "朝阳贸易"
    # revenue 不含税（贷 6001 口径）、receivable 价税合计（借 1122 口径）
    assert sale["revenue"] == 1000.0
    assert sale["receivable"] == 1130.0
    assert "XS1B" in sale["link"]


def test_paid_sale_not_example(book):
    _sale(book, payment_status="paid")
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_sale"] is None


def test_partial_sale_not_example(book):
    # 部收单既有到账又有应收余额，混着两笔事，不进示例
    _sale(book, payment_status="partial")
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_sale"] is None


def test_cancelled_sale_not_example(book):
    _sale(book, status="cancelled")
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_sale"] is None


def test_out_of_period_sale_not_picked(book):
    _sale(book, date=datetime(2026, 6, 30))  # 上季末
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_sale"] is None


def test_walk_in_customer_renders_san_ke(book):
    # 散客（customer_id=None）是系统语义，显示「散客」而不是空字符串
    _sale(book, customer_id=None)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_sale"]["partner"] == "散客"


def test_latest_unpaid_sale_wins(book):
    _sale(book, order_no="XS-OLD", date=datetime(2026, 7, 2), sale_id=11)
    _sale(book, order_no="XS-NEW", date=datetime(2026, 9, 30), sale_id=12)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert "XS-NEW" in data["example_sale"]["link"]


def test_settling_receipt_becomes_example(book):
    _sale(book)
    _receipt(book)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    receipt = data["example_receipt"]
    assert receipt is not None
    assert receipt["date"] == "2026-09-01"
    assert receipt["amount"] == 1130.0
    assert "XS1B" in receipt["link"]


def test_direct_cash_receipt_not_example(book):
    # 现金直收（无核销对象）不是「应收换现金」的例证
    _receipt(book, settled_type=None, settled_id=None)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_receipt"] is None


def test_private_advance_receipt_not_example(book):
    _sale(book)
    _receipt(book, method="private_advance")
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_receipt"] is None


def test_receipt_for_other_book_not_resolved_link(book):
    # 核销对象指向别的账本的销售单：金额日期仍真实，但不给链接（不跨账本回查）
    other = models.Account(id=2, name="别账本", type="company", code="t1b2",
                           taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    book.add(other)
    book.flush()
    book.add(models.SaleOrder(
        id=99, account_id=2, order_no="XS-OTHER", order_type="retail",
        total_price_l1=Decimal("100.00"), tax_amount_l1=Decimal("0"),
        payment_status="paid", status="completed", sale_date_l1=datetime(2026, 8, 1),
    ))
    book.flush()
    _receipt(book, settled_id=99)
    data = build_guide_examples(book, 1, Q_START, Q_END)
    # 收款金额取本账本收款表自身的 amount_l1，仍真实；只拒绝跨账本解析链接
    assert data["example_receipt"]["amount"] == 1130.0
    assert data["example_receipt"]["link"] is None


def test_out_of_period_receipt_not_picked(book):
    _sale(book)
    _receipt(book, date=datetime(2026, 10, 2))  # 下季
    data = build_guide_examples(book, 1, Q_START, Q_END)
    assert data["example_receipt"] is None
