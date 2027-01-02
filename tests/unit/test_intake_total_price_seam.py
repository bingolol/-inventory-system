"""#332: the shared intake line-calculation seam, independent of posting.

Public order writes require a verified source and an authorized command.
This unit test exercises the actual line-saving seam with draft headers,
not a fabricated invoice or a stock cache. Posting is covered separately.
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from commands.orders._lifecycle import OrderLifecycle
from errors import BusinessError, ErrorCode
from factories import ensure_identity_baseline, make_product
from models import Account, PurchaseItem, PurchaseOrder, SaleItem, SaleOrder


@pytest.fixture
def account(db):
    a = Account(id=1, name="测试账本", type="company", code="test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3="city")
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    return a


@pytest.fixture
def products(db, account):
    result = [make_product(db, account.id, name=name, track_inventory=False)
              for name in ("商品一", "商品二")]
    db.commit()
    return result


@pytest.fixture
def sale_draft(db, account):
    order = SaleOrder(account_id=account.id, order_no="TEST-SALE-DRAFT", order_type="retail",
                      payment_status="unpaid", has_invoice_l1=False, status="pending",
                      sale_date_l1=datetime(2026, 6, 1))
    db.add(order)
    db.flush()
    return order


@pytest.fixture
def purchase_draft(db, account):
    order = PurchaseOrder(account_id=account.id, order_no="TEST-PURCHASE-DRAFT", order_type="retail",
                          payment_method="company", payment_status="unpaid", status="pending",
                          inventory_account_code_l3="1405", purchase_date_l1=datetime(2026, 6, 1))
    db.add(order)
    db.flush()
    return order


def _items(products):
    return [
        {"product_id": products[0].id, "quantity_l1": 10, "unit_price_l1": Decimal("10.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("100.00")},
        {"product_id": products[1].id, "quantity_l1": 1, "unit_price_l1": Decimal("5.00"),
         "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("5.00")},
    ]


def _with_line_tax(products):
    items = _items(products)
    items[0]["tax_amount_l1"] = Decimal("13.00")
    items[0]["amount_with_tax_l1"] = Decimal("113.00")
    return items


def test_sale_gross_total_rewrites_lines_and_locks_order_total(db, account, products, sale_draft):
    OrderLifecycle._sale_intake.save_lines(db, account.id, sale_draft, _items(products), None, Decimal("113.00"))
    rows = db.query(SaleItem).filter_by(order_id=sale_draft.id).order_by(SaleItem.id).all()
    assert len(rows) == 2
    assert (rows[0].unit_price_l1, rows[0].total_price_l1) == (Decimal("9.524000"), Decimal("95.24"))
    assert (rows[1].unit_price_l1, rows[1].total_price_l1) == (Decimal("4.760000"), Decimal("4.76"))
    db.refresh(sale_draft)
    assert sale_draft.total_price_l1 == Decimal("113.00")
    assert sale_draft.tax_amount_l1 == Decimal("13.00")


def test_sale_rejects_line_tax_with_gross_total(db, account, products, sale_draft):
    with pytest.raises(BusinessError) as error:
        OrderLifecycle._sale_intake.save_lines(
            db, account.id, sale_draft, _with_line_tax(products), None, Decimal("113.00"))
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert "整单总价" in error.value.data["details"]
    assert db.query(SaleItem).filter_by(order_id=sale_draft.id).count() == 0


def test_purchase_total_distributes_lines_and_locks_order_total(db, account, products, purchase_draft):
    items = [{"product_id": products[0].id, "quantity_l1": 3, "unit_price_l1": Decimal("10.00"),
              "tax_rate_l1": Decimal("0.13"), "total_price_l1": Decimal("30.00")}]
    OrderLifecycle._purchase_intake.save_lines(db, account.id, purchase_draft, items, None, Decimal("100.00"))
    row = db.query(PurchaseItem).filter_by(order_id=purchase_draft.id).one()
    assert (row.unit_price_l1, row.total_price_l1) == (Decimal("33.333333"), Decimal("100.00"))
    db.refresh(purchase_draft)
    assert purchase_draft.total_price_l1 == Decimal("100.00")


def test_purchase_rejects_line_tax_with_total(db, account, products, purchase_draft):
    with pytest.raises(BusinessError) as error:
        OrderLifecycle._purchase_intake.save_lines(
            db, account.id, purchase_draft, _with_line_tax(products), None, Decimal("113.00"))
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert "整单总价" in error.value.data["details"]
    assert db.query(PurchaseItem).filter_by(order_id=purchase_draft.id).count() == 0


def test_sale_cannot_claim_invoice_source_by_number_alone(db, account, products):
    with pytest.raises(BusinessError) as error:
        OrderLifecycle.create_sale_order(
            db=db, account_id=account.id, operator="user", items=_items(products),
            sale_date=date(2026, 6, 1), has_invoice=True, auto_generated_from="NOT-A-REAL-INVOICE",
            payment_status="unpaid", total_price=Decimal("113.00"),
        )
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert "实际未关联原蓝票ID" in error.value.data["details"]
    assert db.query(SaleOrder).filter_by(account_id=account.id).count() == 0


def test_purchase_cannot_claim_invoice_source_by_number_alone(db, account, products):
    with pytest.raises(BusinessError) as error:
        OrderLifecycle.create_purchase_order(
            db=db, account_id=account.id, operator="user", items=_items(products),
            purchase_date=date(2026, 6, 1), inventory_account_code="1405",
            payment_method="company", payment_status="unpaid", auto_generated_from="NOT-A-REAL-INVOICE",
            total_price=Decimal("113.00"),
        )
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert "实际未关联原蓝票ID" in error.value.data["details"]
    assert db.query(PurchaseOrder).filter_by(account_id=account.id).count() == 0
