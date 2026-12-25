"""#477 退货净额与结算状态：按有效退货冲减后派生应收/应付，待核阻断按原总额付款。"""
from datetime import date, datetime
from decimal import Decimal

import pytest

pytestmark = pytest.mark.usefixtures("bootstrap_db")

from commands.base import dispatch
from commands.orders import CreateOrder, ReturnOrder
from enums import PENDING_RECEIPT_PAYMENT_STATUSES, PaymentStatus
from errors import BusinessError, ErrorCode
from models import Payment, Receipt, ReturnAllocation
from services.payable_status import (
    ensure_payment_within_remaining,
    recalculate_payment_status,
    snapshot as payable_snapshot,
)
from services.receivable_status import (
    recalculate_sale_order_status,
    snapshot as receivable_snapshot,
)
from tests.factories import make_customer, make_product, make_supplier

ORDER_DAY = datetime(2026, 8, 1, 10, 0, 0)
SALE_DAY = datetime(2026, 8, 5, 10, 0, 0)
PAY_DAY = datetime(2026, 8, 10, 10, 0, 0)


def _purchase(db, product_id, supplier_id, quantity, unit_price="50.00"):
    return dispatch(CreateOrder(
        order_type="purchase", account_id=1, operator="user",
        items=[{"product_id": product_id, "quantity_l1": quantity,
                "unit_price_l1": unit_price, "tax_rate_l1": 0}],
        supplier_id=supplier_id,
        business_date=ORDER_DAY,
        auto_generated_from="INV-477",
        inventory_account_code="1405",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _sale(db, product_id, customer_id, quantity, unit_price="101.00"):
    return dispatch(CreateOrder(
        order_type="sale", account_id=1, operator="user",
        items=[{"product_id": product_id, "quantity_l1": quantity,
                "unit_price_l1": unit_price, "tax_rate_l1": 0}],
        customer_id=customer_id,
        business_date=SALE_DAY,
        auto_generated_from="INV-477",
        deduct_inventory=True, has_invoice=True,
        payment_method="company", payment_status="unpaid",
    ), db)


def _return(db, order_type, order_id, product_id, quantity):
    return dispatch(ReturnOrder(
        order_type=order_type, account_id=1, operator="user",
        order_id=order_id, return_date="2026-08-09", reason="虚构部分退货",
        items=[{"product_id": product_id, "quantity": quantity}],
    ), db)


def _pay(db, order_id, amount):
    row = Payment(
        account_id=1, payment_type="purchase",
        settled_entity_type="purchase_order", settled_entity_id=order_id,
        amount_l1=Decimal(str(amount)), withholding_tax_amount_l1=Decimal("0"),
        payment_method="company", payment_date_l1=PAY_DAY,
        description="虚构采购付款",
    )
    db.add(row)
    db.flush()
    recalculate_payment_status(db, 1, "purchase_order", order_id)
    db.flush()
    return row


def _receive(db, order_id, amount):
    row = Receipt(
        account_id=1, receipt_type="sale",
        settled_entity_type="sale_order", settled_entity_id=order_id,
        amount_l1=Decimal(str(amount)), receipt_method="company",
        receipt_date_l1=PAY_DAY, description="虚构销售收款",
    )
    db.add(row)
    db.flush()
    recalculate_sale_order_status(db, 1, order_id)
    db.flush()
    return row


def _legacy_allocation(db, order_type, order_id, product_id, return_type):
    row = ReturnAllocation(
        account_id=1, order_type=order_type, order_id=order_id,
        product_id=product_id, return_type=return_type, return_id=999999,
        return_date=date(2026, 8, 9), quantity=Decimal("1"),
        original_quantity=Decimal("2"), cumulative_quantity=Decimal("1"),
        original_cost=Decimal("50"), prior_cost=Decimal("0"),
        current_cost=Decimal("50"), original_tax=Decimal("0"),
        prior_tax=Decimal("0"), current_tax=Decimal("0"),
        basis_json={"source": "legacy_unknown"},
    )
    db.add(row)
    db.flush()
    return row


def test_purchase_return_nets_payable_and_blocks_extra_payment(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    order = _purchase(db, product.id, supplier.id, 2)  # 100.00

    _return(db, "purchase", order.id, product.id, 1)  # 退 50.00
    db.refresh(order)
    assert order.payment_status == PaymentStatus.UNPAID
    snap = payable_snapshot(db, 1, "purchase_order", order.id)
    assert snap["original_total"] == Decimal("100.00")
    assert snap["returned_amount"] == Decimal("50.00")
    assert snap["total"] == Decimal("50.00")
    assert snap["paid"] == Decimal("0.00")
    assert snap["remaining"] == Decimal("50.00")
    assert snap["status"] == PaymentStatus.UNPAID

    ensure_payment_within_remaining(db, 1, "purchase_order", order.id, Decimal("50.00"))
    _pay(db, order.id, "50.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PAID
    snap = payable_snapshot(db, 1, "purchase_order", order.id)
    assert snap["total"] == Decimal("50.00")
    assert snap["paid"] == Decimal("50.00")
    assert snap["remaining"] == Decimal("0.00")
    assert snap["status"] == PaymentStatus.PAID

    count_before = db.query(Payment).filter_by(
        account_id=1, settled_entity_type="purchase_order",
        settled_entity_id=order.id).count()
    with pytest.raises(BusinessError) as exc:
        ensure_payment_within_remaining(db, 1, "purchase_order", order.id, Decimal("10.00"))
    assert exc.value.code is ErrorCode.VALIDATION_ERROR
    assert "该单据已付清，剩余应付 0 元" in exc.value.message
    assert db.query(Payment).filter_by(
        account_id=1, settled_entity_type="purchase_order",
        settled_entity_id=order.id).count() == count_before


def test_sale_return_nets_receivable_and_receipt_marks_paid(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    customer = make_customer(db, 1)
    _purchase(db, product.id, supplier.id, 10)
    order = _sale(db, product.id, customer.id, 2)  # 202.00

    _return(db, "sale", order.id, product.id, 1)  # 退 101.00
    db.refresh(order)
    snap = receivable_snapshot(db, 1, order.id)
    assert snap["original_total"] == Decimal("202.00")
    assert snap["returned_amount"] == Decimal("101.00")
    assert snap["total"] == Decimal("101.00")
    assert snap["received"] == Decimal("0.00")
    assert snap["remaining"] == Decimal("101.00")
    assert snap["status"] == PaymentStatus.UNPAID

    _receive(db, order.id, "50.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PARTIAL
    assert receivable_snapshot(db, 1, order.id)["remaining"] == Decimal("51.00")

    _receive(db, order.id, "51.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PAID
    snap = receivable_snapshot(db, 1, order.id)
    assert snap["total"] == Decimal("101.00")
    assert snap["received"] == Decimal("101.00")
    assert snap["remaining"] == Decimal("0.00")
    assert snap["status"] == PaymentStatus.PAID


def test_sale_return_with_full_receipt_is_paid_not_partial(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    customer = make_customer(db, 1)
    _purchase(db, product.id, supplier.id, 10)
    order = _sale(db, product.id, customer.id, 2)  # 202.00
    _return(db, "sale", order.id, product.id, 1)  # 退 101.00

    _receive(db, order.id, "101.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PAID
    snap = receivable_snapshot(db, 1, order.id)
    assert snap["remaining"] == Decimal("0.00")
    assert snap["status"] == PaymentStatus.PAID


def test_normal_installments_without_return_are_not_blocked(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    order = _purchase(db, product.id, supplier.id, 2)  # 100.00

    _pay(db, order.id, "30.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PARTIAL
    snap = payable_snapshot(db, 1, "purchase_order", order.id)
    assert snap["returned_amount"] == Decimal("0.00")
    assert snap["remaining"] == Decimal("70.00")
    ensure_payment_within_remaining(db, 1, "purchase_order", order.id, Decimal("70.00"))

    _pay(db, order.id, "70.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.PAID
    assert payable_snapshot(db, 1, "purchase_order", order.id)["remaining"] == Decimal("0.00")


def test_purchase_unverifiable_return_marks_needs_review_and_blocks_payment(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    order = _purchase(db, product.id, supplier.id, 2)  # 100.00
    _legacy_allocation(db, "purchase_order", order.id, product.id, "purchase_return")

    snap = payable_snapshot(db, 1, "purchase_order", order.id)
    assert snap["needs_review"] is True
    assert snap["status"] == PaymentStatus.NEEDS_REVIEW
    assert snap["total"] is None
    assert snap["remaining"] is None
    assert "对应的退货单不存在" in snap["review_reason"]

    recalculate_payment_status(db, 1, "purchase_order", order.id)
    db.flush()
    db.refresh(order)
    assert order.payment_status == PaymentStatus.NEEDS_REVIEW

    count_before = db.query(Payment).count()
    with pytest.raises(BusinessError) as exc:
        ensure_payment_within_remaining(db, 1, "purchase_order", order.id, Decimal("50.00"))
    assert exc.value.code is ErrorCode.ORDER_SETTLEMENT_NEEDS_REVIEW
    assert "不能按原单总额 100.00 元继续付款" in exc.value.message
    assert "待核" in exc.value.message
    assert db.query(Payment).count() == count_before


def test_sale_unverifiable_return_marks_needs_review_and_leaves_collection_queue(db):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
    supplier = make_supplier(db, 1)
    customer = make_customer(db, 1)
    _purchase(db, product.id, supplier.id, 10)
    order = _sale(db, product.id, customer.id, 2)  # 202.00
    _legacy_allocation(db, "sale_order", order.id, product.id, "sale_return")

    snap = receivable_snapshot(db, 1, order.id)
    assert snap["needs_review"] is True
    assert snap["status"] == PaymentStatus.NEEDS_REVIEW
    assert snap["total"] is None
    assert snap["remaining"] is None

    recalculate_sale_order_status(db, 1, order.id)
    db.flush()
    db.refresh(order)
    assert order.payment_status == PaymentStatus.NEEDS_REVIEW
    assert PaymentStatus.NEEDS_REVIEW not in PENDING_RECEIPT_PAYMENT_STATUSES

    # 收款本身不拦（预收口径），但状态保持待核、不给出剩余应收
    _receive(db, order.id, "50.00")
    db.refresh(order)
    assert order.payment_status == PaymentStatus.NEEDS_REVIEW
    snap = receivable_snapshot(db, 1, order.id)
    assert snap["received"] == Decimal("50.00")
    assert snap["remaining"] is None
